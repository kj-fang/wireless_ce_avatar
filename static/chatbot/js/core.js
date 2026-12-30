    let logLoaded = false;
    let skillsLoaded = false;
    let autoAnalyzeTriggered = false;

    const CHATBOT_API = (window.CHATBOT && window.CHATBOT.api) || '';

    // ── Utilities ──────────────────────────────────────────────────
    function autoResize(el) {
        el.style.height = 'auto';
        el.style.height = Math.min(el.scrollHeight, 120) + 'px';
    }

    function onChatInput(el) {
        if (typeof window.onUserInputChange === 'function') {
            window.onUserInputChange(el);
            return;
        }
        autoResize(el);
    }

    function handleEnter(e) {
        if (e.key === 'Enter' && !e.shiftKey) {
            e.preventDefault();
            onSendBtnClick();
        }
    }

    // ── Stop / abort support ───────────────────────────────────────
    // While a tools-mode analysis streams, the Send button becomes a red Stop
    // button. Clicking it aborts the SSE stream locally (via the shared
    // window.__streamCtl AbortController that each chat runtime installs) AND
    // asks the backend to halt the running analysis — its agent loop bails out
    // at the next reasoning-step boundary.
    //
    // Lives here rather than in each profile because only the endpoint differs,
    // and that already comes from CHATBOT_API.
    let __chatStreaming = false;

    function isChatStreaming() { return __chatStreaming; }

    (function initDownloadResultButton() {
        const button = document.getElementById('back-to-download-result');
        if (!button) return;
        const token = new URLSearchParams(window.location.search).get('return_token');
        let available = false;
        let checking = false;

        window.refreshDownloadResultButton = function () {
            const busy = isChatStreaming() || window.__echoChatBusy || window.ChatbotSnippets?.busy;
            button.disabled = !available || checking || !!busy;
            button.title = busy ? 'Back to Download Results (wait for the current response)' :
                available ? 'Back to Download Results' : 'Back to Download Results (unavailable)';
            button.parentElement.title = button.title;
        };

        async function checkAvailability() {
            if (!token) return false;
            try {
                const query = new URLSearchParams({return_token: token});
                const response = await fetch(`/download_result_status?${query}`, {cache: 'no-store'});
                available = response.ok && !!(await response.json()).available;
            } catch (error) {
                available = false;
            }
            window.refreshDownloadResultButton();
            return available;
        }

        button.addEventListener('click', async function () {
            if (button.disabled) return;
            checking = true;
            window.refreshDownloadResultButton();
            const valid = await checkAvailability();
            checking = false;
            window.refreshDownloadResultButton();
            if (!valid) {
                alert('The download results are no longer available for this analysis.');
                return;
            }
            if (!button.disabled) {
                const query = new URLSearchParams({return_token: token});
                window.location.href = `/download_result?${query}`;
            }
        });
        window.addEventListener('focus', checkAvailability);
        window.addEventListener('pageshow', checkAvailability);
        checkAvailability();
    })();

    function setSendBtnStopMode() {
        __chatStreaming = true;
        window.refreshDownloadResultButton?.();
        window.refreshChatRecipientAvailability?.();
        // Before the early return below: a profile with no Send button still
        // has skill cards, and they must go inert too.
        setSkillCardsEnabled(false);
        const btn = document.getElementById('send-btn');
        if (!btn) return;
        btn.disabled = false;
        btn.classList.add('stopping');
        btn.textContent = 'Stop ■';
    }

    function setSendBtnSendMode() {
        __chatStreaming = false;
        window.refreshDownloadResultButton?.();
        window.refreshChatRecipientAvailability?.();
        setSkillCardsEnabled(true);
        window.__streamCtl = null;
        const btn = document.getElementById('send-btn');
        if (!btn) return;
        btn.classList.remove('stopping');
        btn.textContent = 'Send ↑';
        // Re-derive the disabled state from the current input validity on the
        // profiles that gate Send (BT / Wi-Fi); plain enable elsewhere (NW).
        if (typeof window.validateUserInput === 'function') window.validateUserInput(false);
        else btn.disabled = false;
    }

    // Single click entry point for the Send/Stop button (and the Enter key).
    function onSendBtnClick() {
        if (__chatStreaming) { stopChat(); return; }
        if (window.ChatbotSnippets?.busy) return;
        if (window.ChatbotSnippets?.active) {
            window.ChatbotSnippets.send();
            return;
        }
        if (window.__echoChatBusy) return;
        if (window.__chatRecipient === 'echo' && typeof window.sendEchoMessage === 'function') {
            window.sendEchoMessage();
            return;
        }
        sendMessage();
    }

    async function stopChat() {
        // Stop rendering immediately by aborting the active stream.
        if (window.__streamCtl) { try { window.__streamCtl.abort(); } catch (e) {} }
        // Drop any queued multi-incident continuations so the chain ends here.
        window.__multiTimeContext = null;
        // Ask the backend to halt the running analysis (cooperative cancel).
        try {
            await fetch(`${CHATBOT_API}/chat/stop`, {
                method: 'POST',
                headers: {'Content-Type': 'application/json'},
                body: JSON.stringify({ conversation_id: window.__feedbackConversationId || '' }),
            });
        } catch (e) { /* best-effort */ }
        removeTyping();
        appendAssistantText('⏹️ Analysis stopped by user.');
        setSendBtnSendMode();
    }

    // Unique id for one "Agent Processing Steps" card. A timestamp alone is
    // not enough: history replay builds cards synchronously in a loop, so two
    // can land in the same millisecond, and getElementById would then hand the
    // second card's steps — and its collapse toggle — to the first one.
    function __nextAgentCardId() {
        window.__agentProcessCardSeq = (window.__agentProcessCardSeq || 0) + 1;
        return 'agent-process-' + Date.now() + '-' + window.__agentProcessCardSeq;
    }
    window.__nextAgentCardId = __nextAgentCardId;

    function scrollBottom() {
        const w = document.getElementById('chat-window');
        w.scrollTop = w.scrollHeight;
    }

    function hideWelcome() {
        const w = document.getElementById('welcome-msg');
        if (w) w.remove();
    }

    function escapeHtml(s) {
        return String(s)
            .replace(/&/g, '&amp;').replace(/</g, '&lt;')
            .replace(/>/g, '&gt;').replace(/"/g, '&quot;');
    }

    // ttlMs (optional): when > 0, auto-clear this status after that many ms
    // (used for transient "✔ loaded / resumed" confirmations so they don't
    // permanently occupy the sidebar). A newer message cancels the pending
    // hide, and the hide only fires if the same message is still showing.
    function showStatus(el, msg, type, ttlMs) {
        el.textContent = msg;
        el.className = 'log-status ' + type;
        el.style.display = 'block';
        if (el._hideTimer) { clearTimeout(el._hideTimer); el._hideTimer = null; }
        if (ttlMs && ttlMs > 0) {
            el._hideTimer = setTimeout(function () {
                if (el.textContent === msg) {
                    el.className = 'log-status';
                    el.textContent = '';
                    el.style.display = 'none';
                }
            }, ttlMs);
        }
    }

    // ── Append messages ────────────────────────────────────────────
    function appendUserMsg(text) {
        hideWelcome();
        const row = document.createElement('div');
        row.className = 'msg-row user';
        row.innerHTML = `
            <div class="avatar-icon">👤</div>
            <div class="msg-bubble">${escapeHtml(text)}</div>
        `;
        document.getElementById('chat-window').appendChild(row);
        scrollBottom();
    }

    function appendTyping() {
        hideWelcome();
        const row = document.createElement('div');
        row.className = 'msg-row assistant';
        row.id = 'typing-row';
        row.innerHTML = `
            <div class="avatar-icon">🤖</div>
            <div class="typing-indicator">
                <span class="dot"></span><span class="dot"></span><span class="dot"></span>
                &nbsp;Analysing…
            </div>
        `;
        document.getElementById('chat-window').appendChild(row);
        scrollBottom();
        return row;
    }

    function removeTyping() {
        const t = document.getElementById('typing-row');
        if (t) t.remove();
    }

    // turnId is only supplied by agents that enable the feedback sidecar; the
    // widget is skipped entirely when the page does not define it.
    function appendAssistantText(text, turnId) {
        removeTyping();
        const showFeedback = turnId && typeof renderFeedbackWidget === 'function';
        const row = document.createElement('div');
        row.className = 'msg-row assistant';
        row.innerHTML = `
            <div class="avatar-icon">🤖</div>
            <div class="msg-body">
                <div class="msg-bubble">${marked.parse(text)}</div>
                ${showFeedback ? renderFeedbackWidget(turnId) : ''}
            </div>
        `;
        document.getElementById('chat-window').appendChild(row);
        scrollBottom();
    }

    function toggleReportDetails(toggleBtnId, detailsId) {
        const details = document.getElementById(detailsId);
        const btn = document.getElementById(toggleBtnId);
        if (!details || !btn) return;
        const isHidden = btn.dataset.state === 'hidden';
        if (isHidden) {
            details.classList.remove('hidden');
            btn.dataset.state = 'shown';
            btn.textContent = '\u25b2 Hide Details';
        } else {
            details.classList.add('hidden');
            btn.dataset.state = 'hidden';
            btn.textContent = '\u25bc Show Details';
        }
    }

    // ── Browse for skills YAML file ────────────────────────────
    async function browseYaml() {
        const btn = document.querySelector('#yaml-path-input + .btn-browse');
        btn.textContent = '⏳';
        btn.disabled = true;
        try {
            const res = await fetch(`${CHATBOT_API}/browse_yaml`);
            const data = await res.json();
            if (data.path) {
                document.getElementById('yaml-path-input').value = data.path;
            }
        } catch (e) {
            console.error('Browse YAML failed:', e);
        } finally {
            btn.textContent = '📁';
            btn.disabled = false;
        }
    }

    // ── Load skills from YAML file ──────────────────────────────
    async function loadSkillsYaml() {
        const yamlPath = document.getElementById('yaml-path-input').value.trim();
        const statusEl = document.getElementById('yaml-load-status');
        if (!yamlPath) {
            showStatus(statusEl, 'Please enter a YAML file path.', 'err');
            return;
        }
        statusEl.textContent = 'Loading…';
        statusEl.className = 'log-status';
        statusEl.style.display = 'block';
        try {
            const res = await fetch(`${CHATBOT_API}/load_skills_yaml`, {
                method: 'POST',
                headers: {'Content-Type': 'application/json'},
                body: JSON.stringify({yaml_path: yamlPath})
            });
            const data = await res.json();
            if (data.success) {
                showStatus(statusEl, '✔ ' + data.message, 'ok');
                renderSkills(data.skills);
            } else {
                showStatus(statusEl, '✘ ' + data.error, 'err');
            }
        } catch (e) {
            showStatus(statusEl, '✘ Network error: ' + e.message, 'err');
        }
    }

    // ── Reload skills from shared folder ────────────────────────────
    async function reloadFromShared() {
        const statusEl = document.getElementById('reload-shared-status');
        statusEl.textContent = 'Reloading…';
        statusEl.className = 'log-status';
        statusEl.style.display = 'block';
        try {
            const res = await fetch(`${CHATBOT_API}/reload_from_shared`, {
                method: 'POST',
                headers: {'Content-Type': 'application/json'},
                body: JSON.stringify({})
            });
            const data = await res.json();
            if (data.success) {
                showStatus(statusEl, '✔ ' + data.message, 'ok');
                renderSkills(data.skills);
                skillsLoaded = true;
            } else {
                showStatus(statusEl, '✘ ' + data.error, 'err');
            }
        } catch (e) {
            showStatus(statusEl, '✘ Network error: ' + e.message, 'err');
        }
    }

    // A skill card starts that skill's analysis in the current conversation.
    //
    // Every path that changes the skill list comes back through here --
    // loading a log, importing a YAML, replacing the set, reopening a saved
    // conversation -- so a card built here is the only kind that exists, and
    // an imported skill is clickable for the same reason the others are
    // rather than because its own code path remembered to make it so.
    //
    // A <button> rather than a clickable <div>: it answers the keyboard and
    // carries a real disabled state, which is what the running-analysis
    // guard below relies on. Names and descriptions come out of someone's
    // YAML and are assigned with textContent, never as markup.
    function renderSkills(skills) {
        const container = document.getElementById('skills-list');
        container.innerHTML = '';
        if (!skills || skills.length === 0) {
            const empty = document.createElement('div');
            empty.style.cssText = 'font-size:0.78rem;color:#aaa;';
            empty.textContent = 'No skills loaded.';
            container.appendChild(empty);
            skillsLoaded = false;
        } else {
            skills.forEach((s) => {
                const name = String(s && s.name != null ? s.name : '');
                const card = document.createElement('button');
                card.type = 'button';
                card.className = 'skill-card';
                // Rendered mid-analysis, a card starts out inert like the
                // rest: the list is re-rendered on events that can land while
                // a turn is streaming, and a card that became live merely by
                // being created late would be the one hole in the guard.
                card.disabled = __chatStreaming;
                card.addEventListener('click', () => {
                    if (__chatStreaming) return;
                    sendQuick('Analyse using the ' + name + ' skill');
                });
                const nameEl = document.createElement('div');
                nameEl.className = 'skill-name';
                nameEl.textContent = name;
                card.appendChild(nameEl);
                if (s && s.description) {
                    const description = document.createElement('div');
                    description.className = 'skill-desc';
                    description.textContent = String(s.description);
                    card.appendChild(description);
                }
                container.appendChild(card);
            });
            skillsLoaded = true;
        }
    }

    // Clicking a card starts a turn, so the cards go inert while one runs --
    // a second request would queue behind the first and arrive without the
    // evidence it is still gathering. They follow the Send button, which is
    // already a Stop button for the same stretch of time.
    function setSkillCardsEnabled(enabled) {
        const container = document.getElementById('skills-list');
        if (!container) return;
        Array.from(container.children).forEach((card) => {
            if (card.classList && card.classList.contains('skill-card')) {
                card.disabled = !enabled;
            }
        });
    }

    // ── Agent process cards ─────────────────────────────────────────
    function collapseAgentProcessCard(cardId) {
        const body = document.getElementById(cardId);
        if (!body) return;
        const card = body.closest('.agent-process-card');
        const header = card ? card.querySelector('.agent-process-header') : null;
        if (header && !header.classList.contains('collapsed')) {
            header.classList.add('collapsed');
            body.classList.add('hidden');
            const toggleIcon = header.querySelector('.toggle-icon');
            if (toggleIcon) toggleIcon.textContent = '▼';
        }
    }

    /** Format an elapsed milliseconds value as a human-friendly badge. */
    function fmtElapsed(ms) {
        if (ms < 1000) return `${ms}ms`;
        if (ms < 60000) return `${(ms / 1000).toFixed(1)}s`;
        const m = Math.floor(ms / 60000);
        const s = Math.floor((ms % 60000) / 1000);
        return `${m}m${String(s).padStart(2, '0')}s`;
    }

    // Classify a streamed step by role + content keywords into the CSS class
    // and gutter label that give the process card its colour coding.
    function classifyAgentStep(role, content) {
        if (role === 'token_usage') return { cls: 'step-token', label: '📊 Tokens' };
        if (role === 'error')       return { cls: 'step-error', label: '⛔ Error' };
        if (/Reasoning Step (\d+)/.test(content)) {
            const m = content.match(/Reasoning Step (\d+)/);
            return { divider: true, stepNum: m ? m[1] : null };
        }
        if (/🧠.*Thinking/i.test(content))                     return { cls: 'step-thinking', label: '🧠 Thinking' };
        if (/Invoking skill|fetch_filtered_logs/i.test(content)) return { cls: 'step-skill', label: '🔬 Skill' };
        if (/Tool call|Tool cap|🧭/i.test(content))             return { cls: 'step-tool', label: '🧭 Tools' };
        if (/Conclusion reached|submit_final_report|✅/i.test(content)) return { cls: 'step-done', label: '✅ Done' };
        return { cls: 'step-info', label: 'ℹ️' };
    }

    // Live "Agent Processing Steps" card shared by every profile's streaming
    // loop. The card is created lazily on the first step so a turn that never
    // streams one leaves no empty shell behind.
    function createAgentStepRenderer(options) {
        const opts = options || {};
        const title = opts.title || 'Agent Processing Steps';
        const avatar = opts.avatar || '🤖';
        const startTs = Date.now();
        let lastStepTs = startTs;
        let bodyEl = null;
        let cardId = null;
        const steps = [];

        function buildTimeBadge(elapsedMs, deltaMs) {
            const delta = (deltaMs >= 50)
                ? `<span class="step-time-delta">Δ${fmtElapsed(deltaMs)}</span>`
                : '';
            return `<span class="step-time" title="Elapsed since start · delta from previous step">` +
                   `+${fmtElapsed(elapsedMs)}${delta}</span>`;
        }

        function ensureCard() {
            if (bodyEl) return;
            removeTyping();
            hideWelcome();
            cardId = __nextAgentCardId();
            const html = `
            <div class="agent-process-card">
                <div class="agent-process-header" onclick="
                    this.classList.toggle('collapsed');
                    document.getElementById('${cardId}').classList.toggle('hidden');
                    const icon = this.querySelector('.toggle-icon');
                    icon.textContent = this.classList.contains('collapsed') ? '▼' : '▲';
                ">
                    ${escapeHtml(title)}
                    <span id="${cardId}-summary" style="font-weight:400;font-size:0.75rem;opacity:0.75;margin-left:8px;"></span>
                    <span class="toggle-icon">▲</span>
                </div>
                <div class="agent-process-body" id="${cardId}"></div>
            </div>`;
            const wrapper = document.createElement('div');
            wrapper.className = 'msg-row assistant';
            wrapper.style.maxWidth = '95%';
            wrapper.innerHTML = `<div class="avatar-icon">${avatar}</div><div class="msg-body">${html}</div>`;
            document.getElementById('chat-window').appendChild(wrapper);
            bodyEl = document.getElementById(cardId);
            scrollBottom();
        }

        function append(step) {
            ensureCard();
            steps.push(step);
            const content = (step && step.content) || '';
            const kind = classifyAgentStep((step && step.role) || 'agent', content);

            const now = Date.now();
            const elapsedMs = now - startTs;
            const deltaMs = now - lastStepTs;
            lastStepTs = now;
            const timeBadge = buildTimeBadge(elapsedMs, deltaMs);

            const stepNum = kind.divider ? (kind.stepNum || steps.length) : null;
            bodyEl.insertAdjacentHTML('beforeend', kind.divider
                ? `<div class="agent-step-divider"><span class="step-num">${stepNum}</span>Reasoning Step ${stepNum}${timeBadge}</div>`
                : `<div class="agent-step ${kind.cls}">
                    <span class="step-label">${kind.label}</span>
                    <div class="agent-step-content">${marked.parse(content)}</div>
                    ${timeBadge}
                </div>`);

            const skillsUsed = steps
                .filter(s => s && s.content && s.content.includes('Invoking skill'))
                .map(s => { const m = s.content.match(/`([^`]+)`/); return m ? m[1] : ''; })
                .filter(Boolean);
            const summaryEl = document.getElementById(cardId + '-summary');
            if (summaryEl) {
                summaryEl.textContent =
                    `${steps.length} steps · ${fmtElapsed(elapsedMs)}` +
                    (skillsUsed.length ? ` · Skills: ${skillsUsed.join(', ')}` : '');
            }
            scrollBottom();
        }

        return {
            append,
            steps,
            get cardId() { return cardId; },
            collapse() { if (cardId) collapseAgentProcessCard(cardId); },
        };
    }

    let lazyMdObserver = null;

    function ensureLazyMarkdownObserver() {
        if (lazyMdObserver || !('IntersectionObserver' in window)) return;
        lazyMdObserver = new IntersectionObserver((entries) => {
            entries.forEach((entry) => {
                if (!entry.isIntersecting) return;
                renderLazyMarkdown(entry.target);
                lazyMdObserver.unobserve(entry.target);
            });
        }, { root: null, threshold: 0.01, rootMargin: '200px 0px' });
    }

    function renderLazyMarkdown(el) {
        if (!el || el.dataset.mdRendered === '1') return;
        const raw = el.__mdRaw || el.textContent || '';
        el.innerHTML = marked.parse(raw);
        el.dataset.mdRendered = '1';
    }

    function createLazyStepNode(content) {
        const step = document.createElement('div');
        step.className = 'agent-step';

        const body = document.createElement('div');
        body.className = 'agent-step-content';
        body.textContent = content;
        body.__mdRaw = content;
        body.dataset.mdRendered = '0';
        step.appendChild(body);

        ensureLazyMarkdownObserver();
        if (lazyMdObserver) {
            lazyMdObserver.observe(body);
        } else {
            renderLazyMarkdown(body); // Fallback for older browsers.
        }

        return step;
    }

    function sendQuick(text) {
        if (__chatStreaming || window.ChatbotSnippets?.busy || window.__echoChatBusy) return;
        document.getElementById('user-input').value = text;
        onSendBtnClick();
    }

    // ── Render agent steps with dynamic loading and auto-collapse ────
    function appendAgentProcess(steps) {
        hideWelcome();
        removeTyping();

        const cardId = __nextAgentCardId();
        const skillsUsed = steps
            .filter(s => s.content && s.content.includes('Invoking skill'))
            .map(s => { const m = s.content.match(/`([^`]+)`/); return m ? m[1] : ''; })
            .filter(Boolean);

        const summaryText = `${steps.length} steps` +
            (skillsUsed.length ? ` · Skills: ${skillsUsed.join(', ')}` : '');

        // Create the container (initially collapsed)
        const html = `
        <div class="agent-process-card">
            <div class="agent-process-header" onclick="
                this.classList.toggle('collapsed');
                document.getElementById('${cardId}').classList.toggle('hidden');
                const icon = this.querySelector('.toggle-icon');
                if (this.classList.contains('collapsed')) icon.textContent = '\u25bc';
                else icon.textContent = '\u25b2';
            ">
                Agent Processing Steps
                <span style="font-weight:400;font-size:0.75rem;opacity:0.75;margin-left:8px;">${escapeHtml(summaryText)}</span>
                <span class="toggle-icon">\u25b2</span>
            </div>
            <div class="agent-process-body" id="${cardId}">
            </div>
        </div>`;

        const wrapper = document.createElement('div');
        wrapper.className = 'msg-row assistant';
        wrapper.style.maxWidth = '95%';
        wrapper.innerHTML = `<div class="avatar-icon">🤖</div><div class="msg-body">${html}</div>`;
        document.getElementById('chat-window').appendChild(wrapper);
        scrollBottom();

        // Append steps immediately for smoother UX
        const bodyEl = document.getElementById(cardId);
        steps.forEach((step, idx) => {
            bodyEl.appendChild(createLazyStepNode(step.content || ''));
            if (idx === steps.length - 1) {
                scrollBottom();
            }
        });
    }

// ---- Leaving the page ---------------------------------------------------
// "Back to Avatar" discards the session agent: the loaded log, the
// conversation, the primed context, and any prompt that was applied to this
// conversation but not kept. That is the right behaviour when it is what you
// meant, and nothing to do with navigation when it is not -- so it asks,
// but only when there is something to lose. A page with no log loaded has
// nothing to confirm and should not nag.
window.confirmLeaveChatbot = function (form) {
    if (form && form.dataset.leaving) return false;
    // NW has no log box; its Sleep Study report box stands in for it.
    const box = document.getElementById('log-path-input')
             || document.getElementById('sleepstudy-path-input');
    const path = (box || {}).value || '';
    const ok = !path.trim() || confirm(
        'Leave the analysis?\n\n'
        + 'The loaded log and this conversation are discarded, and a prompt '
        + 'you applied without keeping goes with them.'
    );
    if (ok && form) {
        // Avatar's index can take a while to render; show progress and block a second submit.
        form.dataset.leaving = '1';
        const button = form.querySelector('button[type="submit"]');
        if (button) { button.disabled = true; button.textContent = 'Leaving…'; }
        document.body.style.cursor = 'progress';
    }
    return ok;
};

// ---- Chat runtime shims -------------------------------------------------
// Inline `onclick=` handlers call these as free globals. The profile strategy
// script loads AFTER core.js, so resolve (and memoize) it on first call.
if ((window.CHATBOT || {}).runtime_strategy_script) {
    const _chatRuntime = () => (
        window.__chatRuntime ||
        (window.__chatRuntime = window.createChatRuntimeStrategy(window.CHATBOT || {}))
    );
    for (const name of ['browseLog', 'copyLogPath', 'setLog', 'sendMessage',
                        'appendReport', 'appendIncidentTag', 'tryAutoAnalyzeOnLoad']) {
        window[name] = (...args) => _chatRuntime()[name](...args);
    }
}

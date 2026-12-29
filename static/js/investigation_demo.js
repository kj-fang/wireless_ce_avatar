(() => {
  'use strict';
  const $ = id => document.getElementById(id);
  const nodes = [...document.querySelectorAll('.agent')];
  const logs = Object.fromEntries(nodes.map(node => [node.dataset.role, []]));
  const names = Object.fromEntries(nodes.map(node => [node.dataset.role, node.querySelector('strong').textContent]));
  const token = document.querySelector('meta[name="demo-token"]').content;
  let selected = 'ORCHESTRATOR';
  let lastRole = null;
  let running = false;
  let activeRole = null;
  let sequence = 0;
  const edges = new Map();
  const stage = $('flow-stage');
  const svg = $('flow-arrows');
  const paths = [
    ['ORCHESTRATOR', 'QUESTION_ANSWER'], ['ORCHESTRATOR', 'INVESTIGATION'],
    ['INVESTIGATION', 'EVIDENCE_RETRIEVAL'], ['EVIDENCE_RETRIEVAL', 'INVESTIGATION'],
    ['EVIDENCE_RETRIEVAL', 'LOG_ANALYZER'], ['QUESTION_ANSWER', 'INVESTIGATION'],
    ['QUESTION_ANSWER', 'ORCHESTRATOR'], ['INVESTIGATION', 'ORCHESTRATOR'],
    ['EVIDENCE_RETRIEVAL', 'ORCHESTRATOR'],
    ['LOG_ANALYZER', 'INVESTIGATION'], ['LOG_ANALYZER', 'ORCHESTRATOR'],
  ];
  function boundaryPoint(rect, control, bounds, gap = 7) {
    const center = {x: rect.left + rect.width / 2 - bounds.left, y: rect.top + rect.height / 2 - bounds.top};
    const delta = {x: control.x - center.x, y: control.y - center.y};
    const scale = 1 / Math.max(Math.abs(delta.x) / (rect.width / 2 + gap), Math.abs(delta.y) / (rect.height / 2 + gap));
    return {x: center.x + delta.x * scale, y: center.y + delta.y * scale};
  }
  function drawArrows() {
    const bounds = stage.getBoundingClientRect();
    paths.forEach(([from, to]) => {
      const source = nodes.find(node => node.dataset.role === from).getBoundingClientRect();
      const target = nodes.find(node => node.dataset.role === to).getBoundingClientRect();
      const sourceCenter = {x: source.left + source.width / 2 - bounds.left, y: source.top + source.height / 2 - bounds.top};
      const targetCenter = {x: target.left + target.width / 2 - bounds.left, y: target.top + target.height / 2 - bounds.top};
      const delta = {x: targetCenter.x - sourceCenter.x, y: targetCenter.y - sourceCenter.y};
      const length = Math.hypot(delta.x, delta.y);
      const reciprocal = paths.some(([reverseFrom, reverseTo]) => reverseFrom === to && reverseTo === from);
      const bend = reciprocal ? 28 : 0;
      const control = {
        x: (sourceCenter.x + targetCenter.x) / 2 - delta.y / length * bend,
        y: (sourceCenter.y + targetCenter.y) / 2 + delta.x / length * bend,
      };
      const start = boundaryPoint(source, control, bounds);
      const end = boundaryPoint(target, control, bounds);
      const key = `${from}:${to}`;
      let path = edges.get(key);
      if (!path) {
        path = document.createElementNS('http://www.w3.org/2000/svg', 'path');
        path.classList.add('flow-path');
        path.setAttribute('marker-end', 'url(#arrow-head)');
        path.dataset.from = from;
        path.dataset.to = to;
        svg.append(path); edges.set(key, path);
      }
      if (from === 'EVIDENCE_RETRIEVAL' && to === 'ORCHESTRATOR') {
        const sourcePort = boundaryPoint(source, {x: sourceCenter.x, y: -1}, bounds);
        const targetPort = boundaryPoint(target, {x: targetCenter.x, y: -1}, bounds);
        const topLane = Math.max(2, Math.min(source.top, target.top) - bounds.top - 9);
        path.setAttribute('d', `M ${sourcePort.x} ${sourcePort.y} L ${sourceCenter.x} ${topLane} L ${targetCenter.x} ${topLane} L ${targetPort.x} ${targetPort.y}`);
      } else if (from === 'LOG_ANALYZER' && to === 'ORCHESTRATOR') {
        // Mirrors the EVIDENCE_RETRIEVAL -> ORCHESTRATOR top lane above: a direct
        // line between these two would cut through the Investigation node, since
        // Orchestrator sits vertically between the upper and lower node rows. Route
        // below the bottom row instead - nothing else shares Orchestrator's column.
        const sourcePort = boundaryPoint(source, {x: sourceCenter.x, y: bounds.height + 1}, bounds);
        const targetPort = boundaryPoint(target, {x: targetCenter.x, y: bounds.height + 1}, bounds);
        const bottomLane = Math.min(bounds.height - 2, Math.max(source.bottom, target.bottom) - bounds.top + 9);
        path.setAttribute('d', `M ${sourcePort.x} ${sourcePort.y} L ${sourceCenter.x} ${bottomLane} L ${targetCenter.x} ${bottomLane} L ${targetPort.x} ${targetPort.y}`);
      } else {
        path.setAttribute('d', `M ${start.x} ${start.y} Q ${control.x} ${control.y} ${end.x} ${end.y}`);
      }
    });
  }
  function text(tag, value, className) {
    const element = document.createElement(tag); element.textContent = value;
    if (className) element.className = className;
    return element;
  }
  let usageCost = null;   // {by_call, total_usd, unpriced_models}: sent with the result, so call lines show it afterwards
  const money = value => `$${value < 0.01 ? value.toFixed(4) : value.toFixed(3)}`;
  function costText(usage) {
    if (!usageCost || !(usage.call_id in usageCost.by_call)) return '';
    const value = usageCost.by_call[usage.call_id];
    return value == null ? ' · cost unavailable (no price for this model)' : ` · ${money(value)}`;
  }
  function usageLine(usage) {
    if (!usage) return '';
    const count = value => value == null ? 'unavailable' : value.toLocaleString();
    return `${usage.model_or_deployment || usage.provider || 'Unknown model'}\nInput ${count(usage.input_tokens)} · Output ${count(usage.output_tokens)}\nTotal ${count(usage.total_tokens)} · ${usage.usage_status}${costText(usage)}`
      + (usage.cache_read_tokens || usage.cache_write_tokens
        ? `\nCache read ${count(usage.cache_read_tokens)} · Cache write ${count(usage.cache_write_tokens)}` : '');
  }
  function showRole(role) {
    selected = role;
    nodes.forEach(node => { const chosen = node.dataset.role === role; node.classList.toggle('selected', chosen); node.setAttribute('aria-pressed', String(chosen)); });
    $('activity-role').textContent = names[role].toUpperCase();
    const entries = logs[role];
    $('activity-status').textContent = entries.at(-1)?.phase || 'Ready';
    $('activity-title').textContent = role === 'LOG_ANALYZER' && !entries.length ? 'Beacon Log Agent'
      : entries.at(-1)?.phase === 'started' ? 'Working on this step'
      : entries.at(-1)?.phase === 'failed' ? 'Step interrupted'
      : entries.length ? 'Latest activity' : 'Awaiting input';
    $('activity-log').replaceChildren();
    if (!entries.length) $('activity-log').append(text('p', role === 'LOG_ANALYZER' ? 'No log analysis has run.' : 'No activity yet.', 'empty'));
    [...entries].reverse().forEach(entry => {
      const row = text('div', '', 'activity-entry');
      row.append(text('small', `${entry.sequence.toString().padStart(2, '0')} / ${entry.phase.toUpperCase()} · ROUND ${entry.round || 0}`));
      row.append(text('p', entry.message));
      if (entry.next_step) row.append(text('p', entry.next_step));
      if (entry.answer) row.append(text('p', entry.answer));
      if (entry.search_hints) row.append(text('pre', `Search: ${entry.search_hints.join(', ')}`));
      for (const assessment of entry.assessments || []) row.append(text('pre',
        `[${assessment.source_reference}] ${assessment.relevance}\n${assessment.reason}`));
      for (const evidence of entry.evidence || []) row.append(text('pre', `[${evidence.source_reference}]\n${evidence.excerpt}`));
      if (entry.usage) row.append(text('pre', usageLine(entry.usage)));
      for (const [index, usage] of (entry.usage_calls || []).entries()) {
        const label = role === 'EVIDENCE_RETRIEVAL' ? 'Batch' : 'Model call';
        row.append(text('pre', `${label} ${index + 1}\n${usageLine(usage)}`));
      }
      if (entry.formatter_usage) row.append(text('pre', `Status formatting\n${usageLine(entry.formatter_usage)}`));
      if (entry.model_usage) row.append(text('pre', entry.model_usage));
      if (entry.agent_steps) row.append(text('pre', `Agent steps\n${entry.agent_steps.join('\n')}`));
      if (entry.event_names) row.append(text('pre', `Detected event patterns: ${entry.event_names.join(', ') || 'none'}`));
      for (const observation of entry.observations || []) {
        row.append(text('pre', `Line ${observation.source_location.line_start || 'unknown'}\n${observation.text}`));
      }
      for (const interpretation of entry.interpretations || []) row.append(text('pre', `Unverified agent analysis\n${interpretation}`));
      if (entry.unknowns) row.append(text('pre', `Limitations\n${entry.unknowns.join('\n')}`));
      if (entry.technical_review_status) row.append(text('pre', `Human technical review: ${entry.technical_review_status}`));
      $('activity-log').append(row);
    });
  }
  function progress(event) {
    if (!logs[event.role]) { $('run-state').textContent = event.message; return; }
    event.sequence = ++sequence;
    logs[event.role].push(event);
    const node = nodes.find(item => item.dataset.role === event.role);
    if (event.phase === 'started') {
      activeRole = event.role;
      nodes.forEach(item => item.classList.remove('running'));
      node.classList.remove('completed', 'failed'); node.classList.add('running');
      edges.forEach(path => path.classList.remove('active'));
      const path = edges.get(`${lastRole}:${event.role}`);
      if (path) path.classList.add('visited', 'active');
      lastRole = event.role;
      showRole(event.role);
    } else {
      node.classList.remove('running'); node.classList.add(event.phase === 'failed' ? 'failed' : 'completed');
      if (activeRole === event.role) activeRole = null;
      showRole(event.role);
    }
    node.querySelector('.agent-status').textContent = event.phase === 'started' ? 'Working' : event.phase === 'failed' ? 'Failed' : 'Complete';
    if (event.route) $('route-label').textContent = event.route;
    $('round-count').querySelector('strong').textContent = `${event.round || 0} / 3`;
    $('run-state').textContent = event.phase === 'started' ? `${names[event.role]} working` : event.state || 'Running';
  }
  function result(data) {
    const customer = data.combined_customer_reply || (data.state.status === 'BLOCKED' ? '' : data.customer_reply) || '';
    $('result').classList.remove('empty');
    $('result').textContent = customer || 'No customer-ready draft is available. Manual review is required.';
    $('reviewer-result').textContent = data.reviewer_draft || '';
    $('reviewer-details').hidden = !data.reviewer_draft;
    $('reviewer-details').open = false;
    $('route-label').textContent = data.final_route || 'No route selected';
    const calls = data.state.usage_calls || [];
    const reported = calls.reduce((total, call) => total + (call.total_tokens || 0), 0);
    const missing = calls.some(call => call.total_tokens == null);
    usageCost = data.usage_cost || null;
    const cost = !usageCost || !calls.length ? '' : usageCost.unpriced_models.length
      ? ` · cost unavailable (no price for ${usageCost.unpriced_models.join(', ')})`
      : ` · ${money(usageCost.total_usd)}`;
    $('usage-label').textContent = `${reported.toLocaleString()} reported tokens${missing ? ' · partial total' : ''}${cost}`;
    showRole(selected);
    $('run-state').textContent = data.state.status;
    $('run-state').className = `run-state ${data.state.status === 'COMPLETED' ? 'finished' : ''}`;
    $('round-count').querySelector('strong').textContent = `${data.state.current_round || 0} / ${data.state.max_rounds || 3}`;
    const evidence = data.state.evidence_items || [];
    const assessments = (data.state.agent_decisions || []).filter(item => item.agent === 'EVIDENCE_RETRIEVAL');
    const logFindings = data.state.log_findings || [];
    $('evidence-details').hidden = !evidence.length && !assessments.length && !logFindings.length; $('evidence-list').replaceChildren();
    evidence.forEach(item => {
      const row = text('div', '', 'evidence-row');
      row.append(text('strong', `${item.source_reference} · ${item.relevance}`), text('span', item.raw_excerpt));
      $('evidence-list').append(row);
    });
    assessments.forEach(item => {
      const row = text('div', '', 'evidence-row');
      row.append(text('strong', `${item.input_reference} · ${item.decision}`), text('span', item.reason));
      $('evidence-list').append(row);
    });
    logFindings.forEach(finding => {
      const source = evidence.find(item => item.evidence_id === finding.evidence_id);
      const row = text('div', '', 'evidence-row');
      row.append(text('strong', `${source?.source_reference || finding.evidence_id} · ${finding.event_names.join(', ') || (finding.interpretations?.length ? 'Agent analysis' : 'No recognized events')}`));
      finding.observations.forEach(observation => row.append(text('span', `Line ${observation.source_location.line_start || 'unknown'}: ${observation.text}`)));
      (finding.interpretations || []).forEach(interpretation => row.append(text('span', `Unverified agent analysis: ${interpretation}`)));
      finding.unknowns.forEach(unknown => row.append(text('span', unknown)));
      $('evidence-list').append(row);
    });
  }
  function reset() {
    sequence = 0; lastRole = null; activeRole = null;
    nodes.forEach(node => { logs[node.dataset.role] = []; node.classList.remove('running', 'completed', 'failed'); node.querySelector('.agent-status').textContent = node.classList.contains('unavailable') ? 'Unavailable' : 'Ready'; });
    edges.forEach(path => path.classList.remove('active', 'visited'));
    $('error').hidden = true; $('result').textContent = 'Waiting for result...'; $('result').classList.add('empty');
    $('reviewer-details').hidden = true; $('reviewer-details').open = false; $('reviewer-result').textContent = '';
    usageCost = null;
    $('route-label').textContent = 'Routing pending'; $('usage-label').textContent = 'Awaiting usage';
    $('evidence-details').hidden = true; $('round-count').querySelector('strong').textContent = '0 / 3';
    showRole('ORCHESTRATOR');
  }
  nodes.forEach(node => node.addEventListener('click', () => showRole(node.dataset.role)));

  // Posts a JSON payload to an ndjson stream of {type: progress|result|error} events and drives the robot view.
  async function streamRun(url, payload, controlsSelector) {
    if (running) return;
    running = true; reset();
    document.querySelectorAll(controlsSelector).forEach(element => { element.disabled = true; });
    $('run-state').className = 'run-state running'; $('run-state').textContent = 'Connecting';
    let receivedResult = false;
    try {
      const response = await fetch(url, {method: 'POST', headers: {'Content-Type': 'application/json', 'X-Demo-Token': token}, body: JSON.stringify(payload)});
      if (!response.ok) { const error = await response.json(); throw new Error(error.error || 'Unable to start run'); }
      const reader = response.body.getReader(); const decoder = new TextDecoder(); let buffer = '';
      while (true) {
        const {value, done} = await reader.read();
        buffer += decoder.decode(value || new Uint8Array(), {stream: !done});
        let boundary;
        while ((boundary = buffer.indexOf('\n')) >= 0) {
          const line = buffer.slice(0, boundary); buffer = buffer.slice(boundary + 1);
          if (!line.trim()) continue;
          const item = JSON.parse(line);
          if (item.type === 'progress') progress(item);
          else if (item.type === 'result') { result(item.result); receivedResult = true; }
          else if (item.type === 'error') throw new Error(item.message);
        }
        if (done) break;
      }
      if (!receivedResult) throw new Error('Connection ended before a result was received.');
    } catch (error) {
      $('error').hidden = false; $('error').textContent = error.message;
      if (activeRole) {
        progress({role: activeRole, phase: 'failed', message: error.message});
      }
      $('run-state').textContent = 'Run interrupted';
    } finally {
      running = false; activeRole = null;
      nodes.forEach(node => node.classList.remove('running'));
      edges.forEach(path => path.classList.remove('active'));
      $('run-state').classList.remove('running');
      document.querySelectorAll(controlsSelector).forEach(element => { element.disabled = false; });
    }
  }

  $('replay-form').addEventListener('submit', event => {
    event.preventDefault(); if (running) return;
    const caseNbr = $('replay-case-nbr').value.trim();
    if (!caseNbr) return;
    streamRun('/replay', {case_nbr: caseNbr}, '#replay-form button, #replay-form input');
  });
  async function loadSelection() {
    const caseNbr = $('replay-case-nbr').value.trim();
    if (!caseNbr) return;
    try {
      const response = await fetch('/selection?case_nbr=' + encodeURIComponent(caseNbr), {headers: {'X-Demo-Token': token}});
      const data = await response.json();
      if (!response.ok) throw new Error(data.error || 'Could not load comment range');
      $('selection-start').value = data.start || '';
      $('selection-end').value = data.end || '';
      $('selection-status').textContent = data.start ? 'Selected range: ' + data.start + ' UTC to ' + (data.end ? data.end + ' UTC' : 'latest') : 'No selected range.';
    } catch (error) {
      $('error').hidden = false; $('error').textContent = error.message;
    }
  }
  async function saveSelection(clear) {
    if (running) return;
    const caseNbr = $('replay-case-nbr').value.trim();
    if (!caseNbr) return;
    const start = clear ? '' : $('selection-start').value.trim();
    const end = clear ? '' : $('selection-end').value.trim();
    if (!clear && !start) {
      $('error').hidden = false; $('error').textContent = 'Enter a start time.'; return;
    }
    $('error').hidden = true;
    try {
      const response = await fetch('/selection', {method: 'POST', headers: {'Content-Type': 'application/json', 'X-Demo-Token': token},
                                                   body: JSON.stringify({case_nbr: caseNbr, start, end})});
      const data = await response.json();
      if (!response.ok) throw new Error(data.error || 'Could not save comment range');
      $('selection-start').value = data.start || '';
      $('selection-end').value = data.end || '';
      $('selection-status').textContent = data.start ? 'Selected range: ' + data.start + ' UTC to ' + (data.end ? data.end + ' UTC' : 'latest') : 'No selected range.';
      $('run-state').textContent = data.start ? 'Range saved. Run this case from Handsfree.' : 'Range cleared';
    } catch (error) {
      $('error').hidden = false; $('error').textContent = error.message;
    }
  }
  $('replay-case-nbr').addEventListener('change', loadSelection);
  $('selection-save').addEventListener('click', () => saveSelection(false));
  $('selection-clear').addEventListener('click', () => saveSelection(true));
  $('purge-button').addEventListener('click', async () => {
    if (running) return;
    const caseNbr = $('replay-case-nbr').value.trim();
    if (!caseNbr) return;
    if (!window.confirm('Forget the saved investigation of case ' + caseNbr + '?')) return;
    $('error').hidden = true;
    try {
      const response = await fetch('/purge', {method: 'POST', headers: {'Content-Type': 'application/json', 'X-Demo-Token': token},
                                              body: JSON.stringify({case_nbr: caseNbr, since: $('purge-since').value.trim()})});
      const data = await response.json();
      if (!response.ok) throw new Error(data.error || 'Purge failed');
      $('run-state').textContent = data.state_removed ? 'Case ' + caseNbr + ' purged' : 'Nothing saved for case ' + caseNbr;
    } catch (error) {
      $('error').hidden = false; $('error').textContent = error.message;
    }
  });
  window.addEventListener('beforeunload', event => { if (running) { event.preventDefault(); event.returnValue = ''; } });
  new ResizeObserver(drawArrows).observe(stage);
  drawArrows();
})();
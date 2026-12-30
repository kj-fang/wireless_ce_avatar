const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const test = require('node:test');
const vm = require('node:vm');

const source = fs.readFileSync(path.join(__dirname, '../static/chatbot/js/core.js'), 'utf8');

function createPage(search, initialAvailable) {
    const listeners = {};
    const button = {
        disabled: true,
        parentElement: {},
        addEventListener(name, callback) { listeners[name] = callback; },
    };
    const location = {search, href: ''};
    const window = {
        location,
        addEventListener(name, callback) { listeners[name] = callback; },
    };
    const state = {available: initialAvailable, alerts: []};
    const context = vm.createContext({
        window,
        document: {
            getElementById(id) { return id === 'back-to-download-result' ? button : null; },
            querySelectorAll() { return []; },
        },
        URLSearchParams,
        fetch: async () => ({ok: true, json: async () => ({available: state.available})}),
        alert(message) { state.alerts.push(message); },
    });
    vm.runInContext(source, context);
    return {button, listeners, location, state, window, context};
}

async function settle() {
    await new Promise(resolve => setImmediate(resolve));
}

test('direct entry stays disabled', async () => {
    const page = createPage('', true);
    await settle();
    assert.equal(page.button.disabled, true);
});

test('valid origin returns, but a stale result is rejected', async () => {
    const page = createPage('?return_token=valid', true);
    await settle();
    assert.equal(page.button.disabled, false);
    page.state.available = false;
    await page.listeners.click();
    assert.equal(page.button.disabled, true);
    assert.equal(page.location.href, '');
    assert.equal(page.state.alerts.length, 1);
    page.state.available = true;
    await page.listeners.focus();
    assert.equal(page.button.disabled, false);
    await page.listeners.click();
    assert.equal(page.location.href, '/download_result?return_token=valid');
});

test('streaming, Echo, and snippet responses disable return', async () => {
    const page = createPage('?return_token=valid', true);
    await settle();
    vm.runInContext('setSendBtnStopMode()', page.context);
    assert.equal(page.button.disabled, true);
    assert.match(page.button.parentElement.title, /Back to Download Results/);
    vm.runInContext('setSendBtnSendMode()', page.context);
    assert.equal(page.button.disabled, false);
    page.window.__echoChatBusy = true;
    page.window.refreshDownloadResultButton();
    assert.equal(page.button.disabled, true);
    page.window.__echoChatBusy = false;
    page.window.ChatbotSnippets = {busy: true};
    page.window.refreshDownloadResultButton();
    assert.equal(page.button.disabled, true);
    page.window.ChatbotSnippets.busy = false;
    page.window.refreshDownloadResultButton();
    assert.equal(page.button.disabled, false);
});
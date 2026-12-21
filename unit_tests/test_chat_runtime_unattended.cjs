const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const test = require('node:test');
const vm = require('node:vm');

const source = fs.readFileSync(path.join(__dirname, '../static/chatbot/js/strategies/chat-runtime-base.js'), 'utf8');

function createRuntime({question = 'Investigate', times = [], lastTime = '', detected = []} = {}) {
    let activeTime = times[0] || '';
    const calls = {capture: 0, confirm: 0, requests: []};
    const input = {value: question, style: {}, focus() {}};
    const elements = {'user-input': input, 'send-btn': {disabled: false}};
    const context = {
        window: {__logLastTime: lastTime, __logTimeAxis: true},
        document: {getElementById: (id) => elements[id] || null},
        URL, URLSearchParams, TextDecoder, AbortController, setTimeout,
        _uuid4: () => 'test-id', validateUserInput: () => true,
        _detectIssueTimesInText: () => detected,
        openTimeCaptureModal: () => { calls.capture++; },
        getAllIssueTimesParsed: () => activeTime ? [activeTime] : [],
        _formatEitRowString: (time) => time,
        confirmNoIssueTime: async () => { calls.confirm++; return false; },
        setIssueTimeFromString: (time) => { activeTime = time; return true; },
        checkIssueTime: () => ({valid: !!activeTime, anyFilled: !!activeTime}),
        getIssueTimeString: () => activeTime,
        markIssueTimeUserOwned: () => {},
        trimTrailingTimeConnector: (text) => text,
        stripTimestampsFromDesc: (text) => text,
        clearIssueTime: () => { activeTime = ''; },
        setSendBtnStopMode: () => {}, setSendBtnSendMode: () => {},
        appendUserMsg: () => {}, appendTyping: () => {}, removeTyping: () => {},
        createAgentStepRenderer: () => ({}), getIssueWindowMinutes: () => 5,
        firstRoundSent: false, isAutoFillMode: true,
        fetch: async (_url, request) => {
            calls.requests.push(JSON.parse(request.body));
            return {ok: true, body: {getReader: () => ({read: async () => ({done: true})})}};
        },
    };
    vm.createContext(context);
    vm.runInContext(source + '\nglobalThis.Runtime = ChatRuntimeStrategyBase;', context);
    return {runtime: new context.Runtime({api: '/bt_chatbot'}), calls};
}

test('unattended send bypasses time dialogs and submits the selected time', async () => {
    const {runtime, calls} = createRuntime({question: 'Failure at 10:30:00', times: ['05/25/2026-10:30:00'], detected: [{}]});
    await runtime.sendMessage({unattended: true});
    assert.equal(calls.capture, 0);
    assert.equal(calls.confirm, 0);
    assert.equal(calls.requests.length, 1);
    assert.equal(calls.requests[0].issue_time, '05/25/2026-10:30:00');
});

test('unattended send uses the last log time when no time is selected', async () => {
    const {runtime, calls} = createRuntime({lastTime: '05/25/2026-10:52:30'});
    await runtime.sendMessage({unattended: true});
    assert.equal(calls.confirm, 0);
    assert.equal(calls.requests[0].issue_time, '05/25/2026-10:52:30');
    assert.equal(calls.requests[0].unattended_missing_issue_time, false);
});

test('unattended send reports a missing time and still submits', async () => {
    const {runtime, calls} = createRuntime();
    await runtime.sendMessage({unattended: true});
    assert.equal(calls.confirm, 0);
    assert.equal(calls.requests.length, 1);
    assert.equal(calls.requests[0].issue_time, '');
    assert.equal(calls.requests[0].unattended_missing_issue_time, true);
});

test('manual send still opens the time capture dialog', async () => {
    const {runtime, calls} = createRuntime({detected: [{}]});
    await runtime.sendMessage();
    assert.equal(calls.capture, 1);
    assert.equal(calls.requests.length, 0);
});

test('manual send still asks for confirmation without a time', async () => {
    const {runtime, calls} = createRuntime();
    await runtime.sendMessage();
    assert.equal(calls.confirm, 1);
    assert.equal(calls.requests.length, 0);
});
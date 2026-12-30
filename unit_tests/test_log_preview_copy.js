const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const test = require('node:test');
const vm = require('node:vm');

const source = fs.readFileSync(path.join(__dirname, '../static/chatbot/js/features/log-preview.js'), 'utf8');

function createElement(tag) {
    return {
        tag, style: {}, textContent: '', children: [],
        appendChild(child) { this.children.push(child); },
        get outerHTML() {
            const styles = Object.entries(this.style).map(([name, value]) => `${name}:${value}`).join(';');
            const text = this.textContent.replaceAll('&', '&amp;').replaceAll('<', '&lt;').replaceAll('>', '&gt;');
            return `<${this.tag}${styles ? ` style="${styles}"` : ''}>${text}${this.children.map(child => child.outerHTML).join('')}</${this.tag}>`;
        },
    };
}

function createContext(clipboard, clipboardItem = class ClipboardItem {
    constructor(items) { this.items = items; }
}) {
    const state = {hidden: true, classList: {remove() {}}, textContent: ''};
    const dialog = {querySelector() { return state; }};
    const context = vm.createContext({
        window: {},
        document: {addEventListener() {}, createElement},
        navigator: {clipboard},
        ClipboardItem: clipboardItem,
        Blob,
    });
    vm.runInContext(source, context);
    return {copy: rows => context.copySelectedLogRows(dialog, rows), state};
}

test('copies plain text and escaped HTML with each row color and no line numbers', async () => {
    let copied;
    const page = createContext({async write(items) { copied = items[0].items; }});
    await page.copy([
        {lineNumber: 42, text: '<error> & details\r\n', foreground: '#ff0000', background: '#ffff00'},
        {lineNumber: 43, text: 'next line', foreground: '#0000ff', background: ''},
    ]);
    assert.equal(await copied['text/plain'].text(), '<error> & details\r\nnext line');
    const html = await copied['text/html'].text();
    assert.match(html, /&lt;error&gt; &amp; details/);
    assert.match(html, /color:#ff0000;backgroundColor:#ffff00/);
    assert.match(html, /color:#0000ff/);
    assert.match(html, /<br>/);
    assert.doesNotMatch(html, />42</);
    assert.equal(page.state.hidden, true);
});

test('falls back to plain text when formatted copy is unavailable or fails', async () => {
    for (const clipboard of [
        {async writeText(text) { this.text = text; }},
        {async write() { throw new Error('unsupported'); }, async writeText(text) { this.text = text; }},
    ]) {
        const page = createContext(clipboard);
        await page.copy([{text: 'first\n'}, {text: 'second'}]);
        assert.equal(clipboard.text, 'first\nsecond');
        assert.equal(page.state.hidden, true);
    }
});

test('reports an error if copying plain text also fails', async () => {
    const page = createContext({async writeText() { throw new Error('denied'); }});
    await page.copy([{text: 'line'}]);
    assert.equal(page.state.hidden, false);
    assert.match(page.state.textContent, /denied/);
});
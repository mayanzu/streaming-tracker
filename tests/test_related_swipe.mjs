// 移动端「同类推荐」横滑手势回归探针（node:vm 隔离执行 static/js/app.js 的真实代码）。
// 运行：node tests/test_related_swipe.mjs
// 背景：详情 sheet 的左右滑手势原本会把「同类推荐」横排的滚动抢走，
// 表现为横滑推荐直接跳到另一部作品（上一部/下一部）。
import fs from 'node:fs';
import vm from 'node:vm';
import assert from 'node:assert/strict';

const src = fs.readFileSync('static/js/app.js', 'utf8');

function part(start, end) {
    const from = src.indexOf(start);
    const to = src.indexOf(end, from);
    assert.ok(from >= 0 && to > from, `未找到代码片段: ${start} .. ${end}`);
    return src.slice(from, to);
}

const passed = [];
async function check(name, fn) {
    await fn();
    passed.push(name);
    console.log(`PASS ${name}`);
}

/* ── 伪造 DOM：panel + 触摸事件 ── */
function makeSheet({ panelOverflowX = 'auto' } = {}) {
    const calls = { navigate: [], closed: 0, prevented: 0 };
    const panel = {
        scrollTop: 300,
        style: {},
        handlers: {},
        addEventListener(type, fn) { (this.handlers[type] ||= []).push(fn); },
    };
    const overlay = { style: {}, backgroundColor: '' };
    const document = {
        querySelector: (sel) => (sel === '.modal-panel' ? panel : null),
        getElementById: (id) => (id === 'detail-modal' ? overlay : null),
    };
    const el = (overflowX, parent = null) => ({
        overflowX,
        parentElement: parent,
        style: {},
        tagName: 'DIV',
    });
    const getComputedStyle = (node) => ({ overflowX: node.overflowX || 'visible' });
    const ctx = vm.createContext({
        console,
        document,
        getComputedStyle,
        setTimeout: (fn) => fn(),
        window: { matchMedia: () => ({ matches: true }) },
        navigateDetail: (dir) => calls.navigate.push(dir),
        closeModal: () => { calls.closed += 1; },
        swipeState: null,
        SWIPE_THRESHOLD: 80,
        SWIPE_VELOCITY: 0.4,
    });
    vm.runInContext(
        part('function isInsideHorizontalScroller(', 'function hasActiveFilters()'),
        ctx,
    );
    return { ctx, panel, calls, el };
}

function touch(target, x, y) {
    return { target, touches: [{ clientX: x, clientY: y }], preventDefault() {} };
}
function touchEnd(target) {
    return { target, touches: [], preventDefault() {} };
}

await check('横滑「同类推荐」不再触发上一部/下一部', () => {
    const { ctx, panel, calls, el } = makeSheet();
    // 结构：panel > related-row(overflow-x:auto) > chip
    const row = el('auto');
    const chip = el('visible', row);
    vm.runInContext('setupModalSwipe()', ctx);

    panel.handlers.touchstart[0](touch(chip, 200, 600));
    for (let i = 1; i <= 8; i += 1) {
        panel.handlers.touchmove[0](touch(chip, 200 - i * 20, 600));
    }
    panel.handlers.touchend[0](touchEnd(chip));
    assert.deepEqual(calls.navigate, [], '横滑推荐不应切到另一部作品');
    assert.equal(calls.closed, 0, '横滑推荐不应关闭详情');
});

await check('横滑推荐时不 preventDefault，保留浏览器原生横向滚动', () => {
    const { ctx, panel, el } = makeSheet();
    const row = el('auto');
    const chip = el('visible', row);
    vm.runInContext('setupModalSwipe()', ctx);

    let prevented = 0;
    panel.handlers.touchstart[0](touch(chip, 200, 600));
    for (let i = 1; i <= 6; i += 1) {
        const ev = touch(chip, 200 - i * 20, 600);
        ev.preventDefault = () => { prevented += 1; };
        panel.handlers.touchmove[0](ev);
    }
    assert.equal(prevented, 0, '横滑推荐时不应阻止默认滚动');
});

await check('详情正文横滑仍能切换上一部/下一部', () => {
    const { ctx, panel, calls, el } = makeSheet();
    const overview = el('visible');
    vm.runInContext('setupModalSwipe()', ctx);

    panel.handlers.touchstart[0](touch(overview, 200, 400));
    for (let i = 1; i <= 8; i += 1) {
        panel.handlers.touchmove[0](touch(overview, 200 - i * 20, 400));
    }
    panel.handlers.touchend[0](touchEnd(overview));
    assert.deepEqual(calls.navigate, [1], '正文横滑应切到下一部');
});

await check('横滑推荐不误触卡片点击（滑完落手不跳那部作品）', () => {
    const row = {
        dataset: {},
        listeners: {},
        addEventListener(type, fn, opts) {
            (this.listeners[type] ||= []).push({ fn, capture: Boolean(opts?.capture) });
        },
        removeEventListener(type, fn, opts) {
            const list = this.listeners[type] || [];
            const idx = list.findIndex(h => h.fn === fn && h.capture === Boolean(opts?.capture));
            if (idx >= 0) list.splice(idx, 1);
        },
    };
    const timers = [];
    const ctx = vm.createContext({ console, setTimeout: (fn) => { timers.push(fn); }, row });
    vm.runInContext(part('function setupRelatedRowGestures(', '/* F12/6.9'), ctx);
    vm.runInContext('setupRelatedRowGestures(row)', ctx);

    row.listeners.touchstart[0].fn({ touches: [{ clientX: 200, clientY: 300 }] });
    row.listeners.touchmove[0].fn({ touches: [{ clientX: 120, clientY: 302 }] });
    row.listeners.touchend[0].fn({ touches: [] });

    const swallow = (row.listeners.click || []).find(h => h.capture);
    assert.ok(swallow, '滑动后应注册一个吞掉 click 的捕获监听');
    let stopped = 0;
    swallow.fn({ stopPropagation: () => { stopped += 1; }, preventDefault: () => {} });
    assert.equal(stopped, 1, '滑动后的 click 应被吞掉');
});

await check('轻点（未拖动）不吞 click，仍能打开该推荐', () => {
    const row = {
        dataset: {},
        listeners: {},
        addEventListener(type, fn, opts) {
            (this.listeners[type] ||= []).push({ fn, capture: Boolean(opts?.capture) });
        },
        removeEventListener(type, fn, opts) {
            const list = this.listeners[type] || [];
            const idx = list.findIndex(h => h.fn === fn && h.capture === Boolean(opts?.capture));
            if (idx >= 0) list.splice(idx, 1);
        },
    };
    const ctx = vm.createContext({ console, setTimeout: (fn) => fn(), row });
    vm.runInContext(part('function setupRelatedRowGestures(', '/* F12/6.9'), ctx);
    vm.runInContext('setupRelatedRowGestures(row)', ctx);

    row.listeners.touchstart[0].fn({ touches: [{ clientX: 200, clientY: 300 }] });
    row.listeners.touchend[0].fn({ touches: [] });
    assert.equal((row.listeners.click || []).filter(h => h.capture).length, 0,
        '轻点不应注册吞 click 的监听');
});

console.log(`\n${passed.length} 项探针全部通过`);

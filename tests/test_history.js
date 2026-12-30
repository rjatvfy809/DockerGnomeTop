// Запуск: gjs -m tests/test_history.js
import {formatBytes, formatPercent, niceCeiling} from '../extension/format.js';
import {History, Series, total, WINDOW_SECONDS} from '../extension/history.js';

let failed = 0;

function equal(actual, expected, what) {
    if (JSON.stringify(actual) !== JSON.stringify(expected)) {
        failed++;
        printerr(`FAIL ${what}: ${JSON.stringify(actual)} != ${JSON.stringify(expected)}`);
    }
}

const container = (id, cpu) => ({id, name: id, cpu, ram: 10, gpu: 0, npu: 0});
const sample = (time, containers) => ({time, host: {}, containers});

const series = new Series();
for (let time = 0; time <= WINDOW_SECONDS + 100; time += 10)
    series.push(time, time);
equal(series.points[0][0], 90, 'keeps one point before the window');

equal(total([container('a', 60), container('b', 70)], 'cpu'), 100, 'percent is capped');
equal(total([container('a', null)], 'cpu'), null, 'unknown stays unknown');
equal(total([], 'cpu'), 0, 'no containers means no load');

const history = new History();
history.add(sample(1, [container('a', 1), container('b', 5)]));
equal(history.rows('cpu').map(r => r.container.id), ['b', 'a'], 'sorted by load');
history.add(sample(2, [container('a', 1)]));
equal([...history.containers.keys()], ['a'], 'stopped container is forgotten');

equal(formatPercent(3.44), '3,4%', 'small percent');
equal(formatPercent(null), '—', 'missing percent');
equal(formatBytes(3 * 1024 ** 3), '3,00 ГиБ', 'gibibytes');
equal(niceCeiling('cpu', 0), 5, 'minimal ceiling');
equal(niceCeiling('cpu', 30), 50, 'next step');
equal(niceCeiling('ram', 3 * 1024 ** 3), 4 * 1024 ** 3, 'ram ceiling');

if (failed)
    throw new Error(`${failed} checks failed`);
print('history: ok');

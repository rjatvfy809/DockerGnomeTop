// Подписи значений и шкалы графиков. Без зависимостей от GNOME Shell.

export const METRICS = [
    {key: 'cpu', label: 'CPU', title: 'Процессор', color: '#62a0ea'},
    {key: 'gpu', label: 'GPU', title: 'Видеоядро', color: '#57e389'},
    {key: 'npu', label: 'NPU', title: 'Нейропроцессор', color: '#dc8add'},
    {key: 'ram', label: 'RAM', title: 'Память', color: '#ffa348'},
];

const MIB = 1024 ** 2;
const GIB = 1024 ** 3;
const PERCENT_CEILINGS = [5, 10, 25, 50, 100];

const decimal = (value, digits) => value.toFixed(digits).replace('.', ',');

export function formatPercent(value) {
    if (value === null || value === undefined)
        return '—';
    return `${decimal(value, value < 10 ? 1 : 0)}%`;
}

export function formatBytes(value) {
    if (value === null || value === undefined)
        return '—';
    if (value >= GIB)
        return `${decimal(value / GIB, value < 10 * GIB ? 2 : 1)} ГиБ`;
    return `${Math.round(value / MIB)} МиБ`;
}

export function formatValue(key, value) {
    return key === 'ram' ? formatBytes(value) : formatPercent(value);
}

// Верх шкалы с запасом: малая нагрузка тоже должна быть видна на графике.
export function niceCeiling(key, max) {
    const target = max * 1.15;
    if (key !== 'ram')
        return PERCENT_CEILINGS.find(step => step >= target) ?? 100;
    let ceiling = 64 * MIB;
    while (ceiling < target)
        ceiling *= 2;
    return ceiling;
}

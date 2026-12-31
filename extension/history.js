// История нагрузки за последние 5 минут. Без зависимостей от GNOME Shell.

export const WINDOW_SECONDS = 300;
export const METRIC_KEYS = ['cpu', 'ram', 'gpu', 'npu'];
const SORT_SECONDS = 10;

export class Series {
    constructor() {
        this.points = [];
    }

    push(time, value) {
        this.points.push([time, value]);
        // Одна точка за левым краем остаётся, чтобы линия доходила до края.
        while (this.points.length > 1 && this.points[1][0] < time - WINDOW_SECONDS)
            this.points.shift();
    }

    max() {
        return this.points.reduce((result, [, value]) => Math.max(result, value ?? 0), 0);
    }

    mean(since) {
        const values = this.points
            .filter(([time, value]) => time >= since && value !== null)
            .map(([, value]) => value);
        return values.reduce((a, b) => a + b, 0) / (values.length || 1);
    }
}

const emptySeries = () => Object.fromEntries(METRIC_KEYS.map(key => [key, new Series()]));

// Контейнеры, которые могут нагружать устройство; CPU и RAM доступны всем.
export function users(containers, key) {
    return containers.filter(c => c[`${key}_access`] ?? true);
}

// Сумма по контейнерам; null, если ни одно значение не известно.
export function total(containers, key) {
    const able = users(containers, key);
    const known = able.map(c => c[key]).filter(value => value !== null);
    if (able.length && !known.length)
        return null;
    const sum = known.reduce((a, b) => a + b, 0);
    return key === 'ram' ? sum : Math.min(100, sum);
}

export class History {
    constructor() {
        this._clear();
    }

    _clear() {
        this.total = emptySeries();
        this.host = emptySeries();
        this.containers = new Map();
        this.latest = null;
    }

    add(sample) {
        const {time, host, containers} = sample;
        // Часы перевели назад: старые точки оказались бы в будущем.
        if (this.latest && time < this.latest.time)
            this._clear();
        this.latest = sample;
        const present = new Set(containers.map(c => c.id));
        for (const id of this.containers.keys()) {
            if (!present.has(id))
                this.containers.delete(id);
        }
        for (const key of METRIC_KEYS) {
            this.total[key].push(time, total(containers, key));
            this.host[key].push(time, host[key] ?? null);
        }
        for (const container of containers) {
            if (!this.containers.has(container.id))
                this.containers.set(container.id, emptySeries());
            const series = this.containers.get(container.id);
            for (const key of METRIC_KEYS)
                series[key].push(time, container[key]);
        }
    }

    // Если GPU или NPU не проброшен ни одному контейнеру, сумма всегда была бы нулём,
    // поэтому вместо неё показывается загрузка всего компьютера.
    summary(key) {
        const whole = !users(this.latest.containers, key).length &&
            Boolean(this.latest.host[`${key}_source`]);
        return {whole, series: whole ? this.host[key] : this.total[key]};
    }

    // Контейнеры по убыванию среднего за 10 с, чтобы строки не прыгали.
    rows(key) {
        if (!this.latest)
            return [];
        const since = this.latest.time - SORT_SECONDS;
        return this.latest.containers
            .map(container => ({container, series: this.containers.get(container.id)[key]}))
            .map(row => ({...row, weight: row.series.mean(since)}))
            .sort((a, b) => b.weight - a.weight ||
                a.container.name.localeCompare(b.container.name));
    }
}

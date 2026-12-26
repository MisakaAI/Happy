(function () {
    function fmtNum(value, digits = 2, trim = false) {
        if (value === null || value === undefined || Number.isNaN(Number(value))) {
            return "--";
        }
        const s = Number(value).toFixed(digits);
        return trim ? s.replace(/(\.\d*?[1-9])0+$/, "$1").replace(/\.0+$/, "") : s;
    }

    function fmtDelta(value, digits = 2) {
        if (value === null || value === undefined || Number.isNaN(Number(value))) {
            return "--";
        }
        const n = Number(value);
        const sign = n > 0 ? "+" : "";
        return `${sign}${n.toFixed(digits)}`;
    }

    function fmtPct(value, digits = 2) {
        if (value === null || value === undefined || Number.isNaN(Number(value))) {
            return "--";
        }
        const n = Number(value);
        const sign = n > 0 ? "+" : "";
        return `${sign}${n.toFixed(digits)}%`;
    }

    function deltaClass(value) {
        if (value === null || value === undefined || Number.isNaN(Number(value))) {
            return "is-flat";
        }
        const n = Number(value);
        if (n > 0) return "is-up";
        if (n < 0) return "is-down";
        return "is-flat";
    }

    function deltaTextClass(value) {
        const c = deltaClass(value);
        return c === "is-up" ? "text-up" : c === "is-down" ? "text-down" : "text-flat";
    }

    function todayISO() {
        const now = new Date();
        const y = now.getFullYear();
        const m = String(now.getMonth() + 1).padStart(2, "0");
        const d = String(now.getDate()).padStart(2, "0");
        return `${y}-${m}-${d}`;
    }

    function offsetISO(daysAgo) {
        const now = new Date();
        now.setDate(now.getDate() - daysAgo);
        const y = now.getFullYear();
        const m = String(now.getMonth() + 1).padStart(2, "0");
        const d = String(now.getDate()).padStart(2, "0");
        return `${y}-${m}-${d}`;
    }

    function toYYYYMMDD(isoDate) {
        return String(isoDate || "").replaceAll("-", "");
    }

    function toHHMM(hhmm) {
        return String(hhmm || "").replaceAll(":", "").slice(0, 4);
    }

    function shortTs(ts, multiDay = false) {
        if (!ts) return "--";
        if (multiDay) {
            return ts.length >= 16 ? ts.slice(5, 16) : ts.slice(5);
        }
        return ts.length >= 16 ? ts.slice(11, 16) : ts;
    }

    function kurumiInfo(delta) {
        const isDown = delta !== null && delta !== undefined && Number(delta) < 0;
        return {
            isDown,
            stateClass: isDown ? "is-down" : "is-up",
            img: isDown
                ? "/assets/Fukuga_Kurumi_losscut.webp"
                : "/assets/Fukuga_Kurumi.webp",
            quote: "老实赚钱，很枯燥吧",
        };
    }

    function registerGlassTheme(echartsInstance) {
        if (!echartsInstance) return;
        echartsInstance.registerTheme("happy-glass", {
            backgroundColor: "transparent",
            textStyle: {
                color: "rgba(241, 245, 249, 0.88)",
                fontFamily: '-apple-system, BlinkMacSystemFont, "PingFang SC", "Microsoft YaHei", sans-serif',
            },
            title: {
                textStyle: { color: "#f8fafc", fontSize: 15, fontWeight: 600 },
            },
            legend: {
                textStyle: { color: "rgba(226, 232, 240, 0.72)", fontSize: 12 },
            },
            tooltip: {
                backgroundColor: "rgba(7, 11, 20, 0.92)",
                borderColor: "rgba(255, 255, 255, 0.14)",
                borderWidth: 1,
                textStyle: { color: "#f8fafc", fontSize: 12 },
                extraCssText: "backdrop-filter: blur(14px); border-radius: 12px; box-shadow: 0 12px 30px rgba(0,0,0,0.4);",
            },
            categoryAxis: {
                axisLine: { lineStyle: { color: "rgba(255, 255, 255, 0.14)" } },
                axisTick: { show: false },
                axisLabel: { color: "rgba(148, 163, 184, 0.75)", fontSize: 11 },
                splitLine: { show: false },
            },
            valueAxis: {
                axisLine: { show: false },
                axisTick: { show: false },
                axisLabel: { color: "rgba(148, 163, 184, 0.75)", fontSize: 11 },
                splitLine: { lineStyle: { color: "rgba(255, 255, 255, 0.06)", type: "dashed" } },
            },
        });
    }

    function baseDataZoom(enable) {
        if (!enable) return [];
        return [
            { type: "inside", throttle: 50 },
            {
                type: "slider",
                height: 16,
                bottom: 26,
                borderColor: "rgba(255,255,255,0.1)",
                backgroundColor: "rgba(255,255,255,0.03)",
                fillerColor: "rgba(255,255,255,0.14)",
                handleStyle: { color: "#fff", borderColor: "rgba(255,255,255,0.35)" },
                textStyle: { color: "rgba(148,163,184,0.7)", fontSize: 10 },
            },
        ];
    }

    function offsetDateISO(baseIsoDate, daysOffset) {
        const parts = String(baseIsoDate || "").slice(0, 10).split("-").map(Number);
        if (parts.length !== 3 || parts.some(Number.isNaN)) return todayISO();
        const dt = new Date(parts[0], parts[1] - 1, parts[2]);
        dt.setDate(dt.getDate() + daysOffset);
        const y = dt.getFullYear();
        const m = String(dt.getMonth() + 1).padStart(2, "0");
        const d = String(dt.getDate()).padStart(2, "0");
        return `${y}-${m}-${d}`;
    }

    async function fetchJSON(url, signal) {
        const res = await fetch(url, signal ? { signal } : undefined);
        let payload = null;
        try {
            payload = await res.json();
        } catch {
            // non-JSON response
        }
        if (!res.ok) {
            const detail =
                payload && typeof payload === "object" && payload.detail
                    ? String(payload.detail)
                    : `请求失败 (${res.status})`;
            throw new Error(detail);
        }
        return payload;
    }

    function isAbortError(err) {
        return Boolean(err && err.name === "AbortError");
    }

    function preserveDataZoom(chart, zoomList) {
        if (!chart || !Array.isArray(zoomList) || !zoomList.length) return zoomList;
        try {
            const opt = chart.getOption();
            const current = opt && Array.isArray(opt.dataZoom) && opt.dataZoom[0];
            if (current && typeof current.start === "number" && typeof current.end === "number") {
                return zoomList.map(z => ({ ...z, start: current.start, end: current.end }));
            }
        } catch {
            // ignore if chart has no option yet
        }
        return zoomList;
    }

    function tableCountLabel(total, limit = 200) {
        const n = Number(total) || 0;
        return n > limit ? `最近 ${limit} / 共 ${n} 条` : `${n} 条`;
    }

    window.HappyWeb = {
        fmtNum,
        fmtDelta,
        fmtPct,
        deltaClass,
        deltaTextClass,
        todayISO,
        offsetISO,
        offsetDateISO,
        toYYYYMMDD,
        toHHMM,
        shortTs,
        kurumiInfo,
        registerGlassTheme,
        baseDataZoom,
        preserveDataZoom,
        fetchJSON,
        isAbortError,
        tableCountLabel,
    };
})();

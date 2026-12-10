#!/usr/bin/env node
// Configure Uptime Kuma for bahmni-monitoring through its socket.io API (Kuma has no REST API for this).
//
//   kuma-provision.mjs            create admin user, settings (retention, entry page), Slack alerts, push monitors,
//                                 status page
//   kuma-provision.mjs incident   pin / clear the problem banner on the status page from runtime/state/status.json
//
// Idempotent: monitors are matched by push token (sha256(KUMA_PUSH_SECRET:key)[:32], same as bin/common.py),
// so it can be re-run any time, including after Kuma's database has been reset.
// Uses socket.io-client from Kuma's own node_modules, so nothing extra is installed.

import { createRequire } from "node:module";
import { createHash } from "node:crypto";
import { readFileSync, writeFileSync, existsSync, mkdirSync, renameSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";

const PROJECT_DIR = join(dirname(fileURLToPath(import.meta.url)), "..");
const STATE_DIR = join(PROJECT_DIR, "runtime", "state");
const require = createRequire(join(PROJECT_DIR, "runtime", "uptime-kuma", "package.json"));
const { io } = require("socket.io-client");

function parseEnv(path) {
    const out = {};
    if (!existsSync(path)) return out;
    for (let line of readFileSync(path, "utf8").split(/\r?\n/)) {
        line = line.trim();
        if (!line || line.startsWith("#") || !line.includes("=")) continue;
        if (line.startsWith("export ")) line = line.slice(7).trimStart();
        const i = line.indexOf("=");
        const key = line.slice(0, i).trim();
        let value = line.slice(i + 1).trim();
        if (value.length >= 2 && value[0] === value.at(-1) && (value[0] === "'" || value[0] === '"')) {
            value = value.slice(1, -1);
        }
        out[key] = value;
    }
    return out;
}

const cfg = parseEnv(join(PROJECT_DIR, "config.env"));
// The clinic's .env below config.env, as in bin/common.py: fleet-wide values such as SLACK_WEBHOOK_URL live there.
const clinic = parseEnv(join(cfg.CLINIC_DIR || join(process.env.HOME || "", "bahmni-local", "clinic"), ".env"));
const get = (k, d) => (cfg[k] !== undefined && cfg[k] !== "" ? cfg[k] : clinic[k] !== undefined && clinic[k] !== "" ? clinic[k] : d);
// KUMA_HOST is the address Kuma listens on: 0.0.0.0 is reached from this Mac at 127.0.0.1.
const KUMA_LOCAL_HOST = ["0.0.0.0", "::"].includes(get("KUMA_HOST", "127.0.0.1")) ? "127.0.0.1" : get("KUMA_HOST", "127.0.0.1");
const URL = `${get("KUMA_TLS_CERT") ? "https" : "http"}://${KUMA_LOCAL_HOST}:${get("KUMA_PORT", "3001")}`;
// Node does not read the macOS keychain, so the clinic CA that signed Kuma's certificate is passed in.
const KUMA_CA = get("KUMA_TLS_CA") ? readFileSync(get("KUMA_TLS_CA")) : undefined;
const USER = get("KUMA_ADMIN_USER", "admin");
const PASS = get("KUMA_ADMIN_PASSWORD");
const SECRET = get("KUMA_PUSH_SECRET");
const SLUG = get("KUMA_STATUS_SLUG", "clinic");
const RETENTION = parseInt(get("KUMA_RETENTION_DAYS", "60"), 10);
const PUSH_INTERVAL = parseInt(get("PUSH_INTERVAL_SECONDS", "180"), 10);
const SLACK_WEBHOOK_URL = get("SLACK_WEBHOOK_URL", "");
const SLACK_NAME = "Slack (bahmni-monitoring)";
const RED_TAG = "Red when";   // the tag that puts each check's red condition under its name on the status page
// "{KEY:default}" in a monitors.json condition becomes the threshold the checks use; "{KEY:default|size}" reads
// a compose memory size (6g, 1536m) and writes it as GB.
const asSize = (v) => {
    const m = /^([\d.]+)\s*([kmg]?)b?$/i.exec(String(v).trim());
    if (!m) return v;
    const gb = parseFloat(m[1]) / { "": 1024 ** 3, k: 1024 ** 2, m: 1024, g: 1 }[m[2].toLowerCase()];
    return `${Number.isInteger(gb) ? gb : gb.toFixed(1)} GB`;
};
const fillIn = (text) => text.replace(/\{(\w+):([^}|]*)(\|size)?\}/g, (_, k, d, size) => (size ? asSize(get(k, d)) : get(k, d)));
const CLINIC_SLUG = get("BHS_LOCATION", "clinic");
const CLINIC_NAME = CLINIC_SLUG.charAt(0).toUpperCase() + CLINIC_SLUG.slice(1);
// One line per alert: Kuma's default repeats the monitor name; status and name come from Kuma, the text from bahmni-check.
const SLACK_TEMPLATE = `{{ status }} · ${CLINIC_NAME} · {{ name }}: {{ heartbeatJSON.msg }}`;

if (!PASS || !SECRET) {
    console.error("config.env must set KUMA_ADMIN_PASSWORD and KUMA_PUSH_SECRET (run install.sh)");
    process.exit(2);
}

const token = (key) => createHash("sha256").update(`${SECRET}:${key}`).digest("hex").slice(0, 32);

function saveJson(path, data) {
    mkdirSync(dirname(path), { recursive: true });
    writeFileSync(path + ".tmp", JSON.stringify(data, null, 2));
    renameSync(path + ".tmp", path);
}

function connect() {
    return new Promise((resolve, reject) => {
        const socket = io(URL, { transports: ["websocket"], reconnection: false, timeout: 15000, ca: KUMA_CA });
        const timer = setTimeout(() => reject(new Error(`cannot connect to Kuma at ${URL}`)), 20000);
        // Kuma registers its socket handlers only after sending "info"; anything emitted earlier is dropped.
        socket.once("info", () => { clearTimeout(timer); setTimeout(() => resolve(socket), 100); });
        socket.on("connect_error", (e) => { clearTimeout(timer); reject(e); });
    });
}

function call(socket, event, ...args) {
    return new Promise((resolve, reject) => {
        const timer = setTimeout(() => reject(new Error(`${event}: no answer`)), 30000);
        socket.emit(event, ...args, (res) => { clearTimeout(timer); resolve(res); });
    });
}

async function must(socket, event, ...args) {
    const res = await call(socket, event, ...args);
    if (res && res.ok === false) throw new Error(`${event}: ${res.msg}`);
    return res;
}

let notificationList = [];

async function login(socket) {
    const monitorList = new Promise((resolve) => socket.once("monitorList", resolve));
    socket.on("notificationList", (list) => { notificationList = list || []; });
    if (await call(socket, "needSetup")) {
        await must(socket, "setup", USER, PASS);
        console.log(`created admin user '${USER}'`);
    }
    await must(socket, "login", { username: USER, password: PASS, token: "" });
    return await Promise.race([monitorList, new Promise((r) => setTimeout(() => r({}), 10000))]);
}

const MONITOR_DEFAULTS = {
    type: "push", parent: null, url: "https://", method: "GET", interval: PUSH_INTERVAL,
    retryInterval: PUSH_INTERVAL, resendInterval: 0, maxretries: 0, notificationIDList: {},
    ignoreTls: false, upsideDown: false, expiryNotification: false, maxredirects: 10,
    accepted_statuscodes: ["200-299"], dns_resolve_type: "A", dns_resolve_server: "1.1.1.1",
    docker_container: "", docker_host: null, proxyId: null, kafkaProducerBrokers: [],
    kafkaProducerSaslOptions: { mechanism: "None" }, kafkaProducerSsl: false,
    kafkaProducerAllowAutoTopicCreation: false, rabbitmqNodes: [], conditions: [],
    httpBodyEncoding: "json", active: true,
};

async function provision() {
    const defs = JSON.parse(readFileSync(join(PROJECT_DIR, "monitors.json"), "utf8"));
    const socket = await connect();
    try {
        const existing = Object.values(await login(socket));

        // Settings: history retention and make "/" open the status page.
        const settings = (await must(socket, "getSettings")).data || {};
        Object.assign(settings, { keepDataPeriodDays: RETENTION, entryPage: `statusPage-${SLUG}` });
        await must(socket, "setSettings", settings, PASS);
        console.log(`settings: keep ${RETENTION} days of history, entry page /status/${SLUG}`);

        // Slack: one channel, on every monitor (applyExisting) and on new ones (isDefault, notificationIDList).
        const notificationIDList = {};
        if (SLACK_WEBHOOK_URL) {
            const old = notificationList.find((n) => n.name === SLACK_NAME);
            const res = await must(socket, "addNotification", {
                name: SLACK_NAME, type: "slack", slackwebhookURL: SLACK_WEBHOOK_URL,
                slackusername: `Bahmni ${CLINIC_NAME}`, slackiconemo: ":hospital:",
                slackUseTemplate: true, slackTemplate: SLACK_TEMPLATE, slackrichmessage: false,
                isDefault: true, applyExisting: true, active: true,
            }, old ? old.id : null);
            notificationIDList[res.id] = true;
            console.log(`slack alerts ${old ? "updated" : "added"}: every monitor posts when it turns red or green`);
        } else {
            console.log("slack alerts: none (SLACK_WEBHOOK_URL is not set)");
        }

        // Monitors of checks monitors.json retires: nothing pushes to them any more, so they would turn red.
        for (const key of defs.retired || []) {
            const mon = existing.find((x) => x.pushToken === token(key));
            if (mon) { await must(socket, "deleteMonitor", mon.id); console.log(`removed retired monitor: ${mon.name}`); }
        }

        const tags = (await must(socket, "getTags")).tags;
        const redTag = tags.find((t) => t.name === RED_TAG) || (await must(socket, "addTag", { name: RED_TAG, color: "#6e7781" })).tag;

        // Push monitors, one per check.
        const publicGroupList = [];
        for (const group of defs.groups) {
            const monitorList = [];
            for (const m of group.monitors) {
                const t = token(m.key);
                let mon = existing.find((x) => x.pushToken === t);
                if (!mon) {
                    const res = await must(socket, "add", {
                        ...MONITOR_DEFAULTS, name: m.name, description: m.impact || "", pushToken: t, notificationIDList,
                    });
                    mon = { id: res.monitorID, name: m.name };
                    console.log(`added monitor: ${m.name}`);
                } else if (mon.name !== m.name) {
                    await must(socket, "editMonitor", { ...mon, name: m.name });
                    console.log(`renamed monitor: ${mon.name} -> ${m.name}`);
                }
                const want = fillIn(m.red || "");
                const have = (mon.tags || []).filter((x) => x.tag_id === redTag.id);
                if (!(have.length === 1 && have[0].value === want)) {
                    for (const x of have) await must(socket, "deleteMonitorTag", redTag.id, mon.id, x.value);
                    if (want) await must(socket, "addMonitorTag", redTag.id, mon.id, want);
                }
                monitorList.push({ id: mon.id });
            }
            publicGroupList.push({ name: group.name, monitorList });
        }

        // Status page.
        let page = await call(socket, "getStatusPage", SLUG);
        if (!page.ok) {
            await must(socket, "addStatusPage", defs.statusPage.title, SLUG);
            page = await must(socket, "getStatusPage", SLUG);
            console.log(`created status page /status/${SLUG}`);
        }
        const config = {
            ...page.config,
            slug: SLUG,
            title: defs.statusPage.title,
            description: defs.statusPage.description || "",
            autoRefreshInterval: 30,
            showPoweredBy: false,
            showTags: true,
            footerText: "bahmni-monitoring - checks run every minute on this computer.",
            customCSS: readFileSync(join(PROJECT_DIR, "status-page.css"), "utf8"),
            domainNameList: page.config.domainNameList || [],
            analyticsType: page.config.analyticsType ?? null,
        };
        await must(socket, "saveStatusPage", SLUG, config, page.config.icon || "/icon.svg", publicGroupList);
        console.log(`status page ready: ${URL}/status/${SLUG}`);
    } finally {
        socket.close();
    }
}

async function incident() {
    const status = JSON.parse(readFileSync(join(STATE_DIR, "status.json"), "utf8"));
    const idFile = join(STATE_DIR, "incident.json");
    const saved = existsSync(idFile) ? JSON.parse(readFileSync(idFile, "utf8")) : {};
    const socket = await connect();
    try {
        await login(socket);
        if (status.incident) {
            const res = await must(socket, "postIncident", SLUG, { ...status.incident, id: saved.id });
            saveJson(idFile, { id: res.incident?.id ?? saved.id });
            console.log(`incident pinned: ${status.incident.title}`);
        } else {
            await must(socket, "unpinIncident", SLUG);
            saveJson(idFile, {});
            console.log("incident cleared");
        }
    } finally {
        socket.close();
    }
}

const cmd = process.argv[2] || "provision";
(cmd === "incident" ? incident() : provision()).then(
    () => process.exit(0),
    (e) => { console.error(e.message || e); process.exit(1); },
);

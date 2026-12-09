#!/usr/bin/env node
// Patch the installed Uptime Kuma so the status page keeps itself current without a manual reload.
// Run by install.sh after installing Kuma; safe to re-run (already-patched files are left alone).
//
// Stock Kuma (2.5.x):
//   - the status page's refresh timer reloads only the heartbeat bars; the incident banner is loaded once,
//     when the page opens, so a banner posted or cleared later is never shown until someone reloads;
//   - the incident list API is cached on the server for 5 minutes, and posting an incident does not clear it.
// Patches:
//   1. dist/assets/index-*.js: the refresh timer also reloads the incident list (not in edit mode).
//      The .gz/.br copies Kuma serves to browsers are regenerated.
//   2. server/routers/status-page-router.js: incident list cached for 20 seconds instead of 5 minutes.
//
// If Kuma's code changes and a pattern is not found, this exits with an error instead of guessing;
// the page then still works, it just needs a manual reload to show banner changes.
import { readFileSync, writeFileSync, readdirSync } from "node:fs";
import { join, dirname } from "node:path";
import { fileURLToPath } from "node:url";
import { gzipSync, brotliCompressSync, constants } from "node:zlib";

const KUMA = process.argv[2] || join(dirname(fileURLToPath(import.meta.url)), "..", "runtime", "uptime-kuma");
let failed = false;

function patch(file, find, replace, marker) {
    const text = readFileSync(file, "utf8");
    if (text.includes(marker)) {
        console.log(`   already patched: ${file}`);
        return false;
    }
    const n = text.split(find).length - 1;
    if (n !== 1) {
        console.error(`   PATCH FAILED (pattern found ${n} times, expected 1): ${file}`);
        failed = true;
        return false;
    }
    writeFileSync(file, text.replace(find, replace));
    console.log(`   patched: ${file}`);
    return true;
}

// 1. Status page refresh loop.
const assets = join(KUMA, "dist", "assets");
const LOOP = "setInterval(()=>{this.updateHeartbeatList()},Math.max(5,this.config.autoRefreshInterval)*1e3)";
const LOOP_MARK = "/*bahmni:refresh-incidents*/";
const LOOP_NEW = `setInterval(()=>{this.updateHeartbeatList();${LOOP_MARK}this.enableEditMode||this.loadIncidentHistory()},Math.max(5,this.config.autoRefreshInterval)*1e3)`;
const bundles = readdirSync(assets).filter((f) => f.endsWith(".js") && readFileSync(join(assets, f), "utf8").includes("updateHeartbeatList"));
if (bundles.length !== 1) {
    console.error(`   PATCH FAILED: expected one bundle with the status page, found ${bundles.length}`);
    failed = true;
} else {
    const file = join(assets, bundles[0]);
    if (patch(file, LOOP, LOOP_NEW, LOOP_MARK)) {
        const buf = readFileSync(file);
        writeFileSync(file + ".gz", gzipSync(buf, { level: 9 }));
        writeFileSync(file + ".br", brotliCompressSync(buf, { params: { [constants.BROTLI_PARAM_QUALITY]: 11 } }));
        console.log("   regenerated .gz and .br");
    }
}

// 2. Server-side cache of the incident list.
patch(
    join(KUMA, "server", "routers", "status-page-router.js"),
    'router.get("/api/status-page/:slug/incident-history", cache("5 minutes"),',
    'router.get("/api/status-page/:slug/incident-history", cache("20 seconds"), /* bahmni:incident-cache */',
    "bahmni:incident-cache",
);

process.exit(failed ? 1 : 0);

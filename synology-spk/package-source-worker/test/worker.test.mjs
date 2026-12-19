import assert from "node:assert/strict";
import test from "node:test";

import { filterPackages, handleRequest, matchesArch, meetsFirmware } from "../src/index.js";

const SAMPLE_X86 = {
  packages: [
    {
      package: "gphotos-migrator",
      version: "1.3.0-0009",
      arch: "x86_64 apollolake broadwell broadwellnk geminilake v1000",
      firmware: "7.0-40000",
      link: "https://github.com/0denko/gphotos-to-synology/releases/download/v1.3.0-0009/gphotos-migrator-dsm7-x86_64.spk",
      size: 199444480,
      md5: "d0f80059ebbbbdcc9d3e2f01c133874b",
    },
  ],
};

const SAMPLE_ARM64 = {
  packages: [
    {
      package: "gphotos-migrator",
      version: "1.3.0-0009",
      arch: "aarch64 armada37xx armv8 rtd1296 rtd1619b",
      firmware: "7.0-40000",
      link: "https://github.com/0denko/gphotos-to-synology/releases/download/v1.3.0-0009/gphotos-migrator-dsm7-arm64.spk",
      size: 167874560,
      md5: "3ef95f7af3489324d04a19862523f9a9",
    },
  ],
};

function makeFakeFetch() {
  return async (url) => {
    const s = String(url);
    if (s.endsWith("/packages-x86_64.json")) {
      return new Response(JSON.stringify(SAMPLE_X86), { status: 200 });
    }
    if (s.endsWith("/packages-arm64.json")) {
      return new Response(JSON.stringify(SAMPLE_ARM64), { status: 200 });
    }
    return new Response("Not Found", { status: 404 });
  };
}

test("DSM 7.3 POST for DS3622xs+ (broadwellnk) returns only x86_64 SPK", async () => {
  const req = new Request("https://gphotos-synology-repo.example.workers.dev/", {
    method: "POST",
    headers: { "Content-Type": "application/x-www-form-urlencoded" },
    body: "language=enu&unique=synology_broadwellnk_3622xs%2B&arch=broadwellnk&major=7&minor=3&micro=2&build=72806&nano=0&package_update_channel=stable",
  });
  const resp = await handleRequest(req, {}, makeFakeFetch());
  assert.equal(resp.status, 200);
  assert.match(resp.headers.get("content-type"), /application\/json/);
  assert.match(resp.headers.get("cache-control"), /no-store/);
  const data = await resp.json();
  assert.equal(data.packages.length, 1);
  assert.equal(data.packages[0].version, "1.3.0-0009");
  assert.match(data.packages[0].link, /x86_64\.spk$/);
});

test("DSM 7.2 POST for ARM64 NAS (rtd1619b) returns only arm64 SPK", async () => {
  const req = new Request("https://gphotos-synology-repo.example.workers.dev/", {
    method: "POST",
    headers: { "Content-Type": "application/x-www-form-urlencoded" },
    body: "language=enu&arch=rtd1619b&major=7&minor=2&build=64570&package_update_channel=stable",
  });
  const resp = await handleRequest(req, {}, makeFakeFetch());
  assert.equal(resp.status, 200);
  const data = await resp.json();
  assert.equal(data.packages.length, 1);
  assert.match(data.packages[0].link, /arm64\.spk$/);
});

test("DSM 6.2 POST returns empty packages list (respects firmware 7.0-40000)", async () => {
  const req = new Request("https://gphotos-synology-repo.example.workers.dev/", {
    method: "POST",
    headers: { "Content-Type": "application/x-www-form-urlencoded" },
    body: "arch=broadwellnk&major=6&minor=2&build=25556",
  });
  const resp = await handleRequest(req, {}, makeFakeFetch());
  assert.equal(resp.status, 200);
  const data = await resp.json();
  assert.deepEqual(data.packages, []);
});

test("Unsupported architecture returns empty packages list", async () => {
  const req = new Request("https://gphotos-synology-repo.example.workers.dev/", {
    method: "POST",
    headers: { "Content-Type": "application/x-www-form-urlencoded" },
    body: "arch=evansport&major=7&minor=3&build=72806",
  });
  const resp = await handleRequest(req, {}, makeFakeFetch());
  assert.equal(resp.status, 200);
  const data = await resp.json();
  assert.deepEqual(data.packages, []);
});

test("GET with query params works and browser HTML GET redirects to GitHub Pages", async () => {
  const apiReq = new Request("https://gphotos-synology-repo.example.workers.dev/?arch=x86_64&major=7");
  const apiResp = await handleRequest(apiReq, {}, makeFakeFetch());
  assert.equal(apiResp.status, 200);
  const data = await apiResp.json();
  assert.equal(data.packages.length, 1);
  assert.match(data.packages[0].link, /x86_64\.spk$/);

  const browserReq = new Request("https://gphotos-synology-repo.example.workers.dev/", {
    method: "GET",
    headers: { Accept: "text/html,application/xhtml+xml" },
  });
  const browserResp = await handleRequest(browserReq, {}, makeFakeFetch());
  assert.equal(browserResp.status, 302);
  assert.equal(browserResp.headers.get("location"), "https://0denko.github.io/gphotos-synology-repo/");
});

test("matchesArch, meetsFirmware, and filterPackages edge cases", () => {
  assert.equal(matchesArch("x86_64 broadwellnk", "broadwellnk"), true);
  assert.equal(matchesArch("noarch", "armada38x"), true);
  assert.equal(matchesArch("x86_64", "rtd1619b"), false);
  assert.equal(meetsFirmware({ major: 7, minor: 0, build: 40000 }, "7.0-40000"), true);
  assert.equal(meetsFirmware({ major: 7, minor: 0, build: 39999 }, "7.0-40000"), false);
  assert.equal(meetsFirmware({ major: 7, minor: 3, build: 72806 }, "7.0-40000"), true);

  const betaFiltered = filterPackages(
    [{ package: "gphotos-migrator", arch: "x86_64", firmware: "7.0-40000", beta: true }],
    { arch: "x86_64", major: 7, minor: 3, build: 72806, channel: "stable" },
  );
  assert.deepEqual(betaFiltered, []);
});

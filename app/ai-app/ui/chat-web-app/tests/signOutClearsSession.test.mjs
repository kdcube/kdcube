import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import test from "node:test";
import {fileURLToPath} from "node:url";
import ts from "typescript";

// Sign-out must end the app's session in the browser, not only the identity
// provider's: the auth cookies are __Secure- cookies holding JWTs, and a
// browser keeps them unless they are expired with the attributes they were set
// with (a __Secure- cookie written without Secure is ignored).

const testRoot = path.dirname(fileURLToPath(import.meta.url));
const load = async (relative) => {
    const sourcePath = path.resolve(testRoot, relative);
    const compiled = ts.transpileModule(fs.readFileSync(sourcePath, "utf8"), {
        compilerOptions: {module: ts.ModuleKind.ES2022, target: ts.ScriptTarget.ES2022},
        fileName: sourcePath,
    }).outputText;
    return import(`data:text/javascript;base64,${Buffer.from(compiled).toString("base64")}`);
};
const source = (relative) => fs.readFileSync(path.resolve(testRoot, relative), "utf8");

const written = [];
globalThis.document = {
    get cookie() { return ""; },
    set cookie(value) { written.push(value); },
};
const {removeCookie, setCookie} = await load("../src/utils/cookies.ts");
const {runCognitoLogout} = await load("../src/features/auth/cognitoLogout.ts");

const attributes = (cookie) => cookie.split("; ").slice(1).map((part) => part.split("=")[0]);

test("removing a cookie writes it again, expired, with the attributes it was set with", () => {
    written.length = 0;
    const opts = {secure: true, sameSite: "Strict", domain: "app.example.test", path: "/"};
    setCookie("__Secure-LATC", "token", opts);
    removeCookie("__Secure-LATC", opts);
    const [set, removed] = written;
    assert.match(removed, /^__Secure-LATC=;/);
    assert.match(removed, /Expires=Thu, 01 Jan 1970 00:00:00 GMT/);
    assert.deepEqual(attributes(removed).filter((a) => a !== "Expires"), attributes(set));
    assert.ok(removed.includes("; Secure"));
    assert.ok(removed.includes("; Domain=app.example.test"));
    assert.ok(removed.includes("; SameSite=Strict"));
});

test("a __Secure- or __Host- cookie is always removed with Secure, even when no options are given", () => {
    for (const name of ["__Secure-LITC", "__Host-kdcube-login"]) {
        written.length = 0;
        removeCookie(name);
        assert.ok(written[0].includes("; Secure"), `${name} removal must carry Secure: ${written[0]}`);
    }
    written.length = 0;
    removeCookie("plain");
    assert.ok(!written[0].includes("; Secure"), "an unprefixed cookie keeps the options it was given");
});

test("the middleware removes the auth cookies with the options it sets them with", () => {
    const middleware = source("../src/features/auth/authMiddleware.ts");
    assert.ok(middleware.includes("removeCookie(selectAuthCookieName(store.getState()), selectAuthCookieOpts(store.getState()))"));
    assert.ok(middleware.includes("removeCookie(selectIdCookieName(store.getState()), selectAuthCookieOpts(store.getState()))"));
    assert.ok(middleware.includes("new CognitoAuth({removeCookies})"));
});

const recorder = ({postFails = false, revokeFails = false} = {}) => {
    const calls = [];
    return {
        calls,
        steps: {
            removeCookies: () => calls.push("cookies"),
            postLogout: async () => {
                calls.push("post");
                if (postFails) throw new Error("network down");
            },
            revokeRefreshToken: async () => {
                calls.push("revoke");
                if (revokeFails) throw new Error("no revocation endpoint");
            },
            signoutRedirect: async () => calls.push("redirect"),
        },
    };
};

test("Cognito logout clears the cookies and ends the platform session before leaving for the provider", async () => {
    const {calls, steps} = recorder();
    await runCognitoLogout(steps);
    assert.deepEqual(calls, ["cookies", "post", "revoke", "redirect"]);
});

test("a failed server logout or revocation never blocks the sign-out", async () => {
    for (const failures of [{postFails: true}, {revokeFails: true}, {postFails: true, revokeFails: true}]) {
        const {calls, steps} = recorder(failures);
        await runCognitoLogout(steps);
        assert.deepEqual(calls, ["cookies", "post", "revoke", "redirect"]);
    }
});

test("a platform logout or revocation that never answers does not delay the redirect beyond the bound", async () => {
    const calls = [];
    const never = () => new Promise(() => {});
    const steps = {
        removeCookies: () => calls.push("cookies"),
        postLogout: () => { calls.push("post"); return never(); },
        revokeRefreshToken: () => { calls.push("revoke"); return never(); },
        signoutRedirect: async () => calls.push("redirect"),
    };
    const started = Date.now();
    let guard;
    const outcome = await Promise.race([
        runCognitoLogout(steps, {stepTimeoutMs: 20}).then(() => "redirected"),
        new Promise((resolve) => { guard = setTimeout(() => resolve("stuck"), 1000); }),
    ]);
    clearTimeout(guard);
    assert.equal(outcome, "redirected", `the sign-out waited on a step that never answered: ${calls.join(", ")}`);
    assert.deepEqual(calls, ["cookies", "post", "revoke", "redirect"]);
    assert.ok(Date.now() - started < 1000);
});

test("the Cognito handler's LOG_OUT runs the logout sequence, not a bare signoutRedirect", () => {
    const cognito = source("../src/features/auth/cognitoAuth.ts");
    const start = cognito.indexOf("case LOG_OUT:");
    const body = cognito.slice(start, cognito.indexOf("case LOG_IN_CALLBACK:"));
    assert.ok(body.includes("runCognitoLogout("));
    assert.ok(body.includes("removeCookies: this.deps.removeCookies"));
    assert.ok(body.includes("/api/platform/logout"));
    assert.ok(body.includes('revokeTokens(["refresh_token"])'));
    assert.ok(body.includes("signal: AbortSignal.timeout(LOGOUT_STEP_TIMEOUT_MS)"), "the logout fetch is bounded too");
});

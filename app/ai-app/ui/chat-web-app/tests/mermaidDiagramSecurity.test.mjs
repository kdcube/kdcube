import assert from "node:assert/strict";
import fs from "node:fs";
import {createRequire} from "node:module";
import path from "node:path";
import test from "node:test";
import {fileURLToPath} from "node:url";
import vm from "node:vm";
import React from "react";
import ts from "typescript";

// MermaidDiagram renders diagrams written by agents and users and inserts the
// resulting SVG as HTML. Mermaid's 'loose' security level keeps javascript:
// links and click bindings from the diagram text in that SVG; 'strict' (the
// mermaid default) sanitizes labels and drops them. These tests run the real
// component with a stand-in mermaid and pin the configuration it initializes.

const testRoot = path.dirname(fileURLToPath(import.meta.url));
const sourcePath = path.resolve(testRoot, "../src/components/MermaidDiagram.tsx");
const source = fs.readFileSync(sourcePath, "utf8");
const compiled = ts.transpileModule(source, {
    compilerOptions: {
        module: ts.ModuleKind.CommonJS,
        target: ts.ScriptTarget.ES2022,
        jsx: ts.JsxEmit.ReactJSX,
    },
    fileName: sourcePath,
}).outputText;
const require = createRequire(import.meta.url);

function loadComponent() {
    const calls = {initialize: [], render: []};
    const mermaid = {
        initialize: config => calls.initialize.push(config),
        render: (id, chart) => {
            calls.render.push({id, chart});
            return Promise.resolve({svg: "<svg></svg>"});
        },
    };
    const modules = {
        "mermaid": {default: mermaid},
        "react": React,
        "react/jsx-runtime": require("react/jsx-runtime"),
        "lucide-react": {Loader2: () => null},
    };
    const exports = {};
    vm.runInNewContext(compiled, {
        exports,
        console,
        require: name => {
            assert.ok(Object.hasOwn(modules, name), `Unmocked MermaidDiagram boundary: ${name}`);
            return modules[name];
        },
    }, {filename: sourcePath});
    return {component: exports.default, calls};
}

test("mermaid is initialized once, with the strict security level", () => {
    const {calls} = loadComponent();
    assert.equal(calls.initialize.length, 1);
    const config = calls.initialize[0];
    assert.equal(config.securityLevel, "strict");
    assert.equal(config.startOnLoad, false);
});

test("no setting re-enables HTML labels or a weaker security level", () => {
    const {calls} = loadComponent();
    const config = calls.initialize[0];
    // HTML labels are what 'loose' exists for; they must stay off wherever mermaid accepts them.
    assert.notEqual(config.htmlLabels, true);
    assert.notEqual(config.flowchart?.htmlLabels, true);
    assert.ok(!["loose", "antiscript", "sandbox"].includes(config.securityLevel));
    // A later initialize or a directive-style override in the source would bypass the check above.
    assert.equal((source.match(/mermaid\.initialize\(/g) ?? []).length, 1);
    assert.doesNotMatch(source, /securityLevel\s*:\s*['"]loose['"]/);
});

// Read-only extraction/bundling. Writes only this deliverable's HTML.
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { createRequire } from 'node:module';
const here = path.dirname(fileURLToPath(import.meta.url));
const root = path.resolve(here, '../..');
const src = path.join(root, 'frontend/src');
const require = createRequire(path.join(root, 'frontend/package.json'));
const { parse } = require('@babel/parser');
const { build } = require('esbuild');
const read = p => fs.readFileSync(p, 'utf8');
const app = read(path.join(src, 'App.jsx'));
const ast = parse(app, { sourceType: 'module', plugins: ['jsx'] });
const names = ['Err', 'Bar', 'Profile', 'Learn', 'Passport', 'DataRights', 'PublicPassport', 'CandidateJobs', 'CandidateApplications'];
const chunks = names.map(name => {
  const node = ast.program.body.find(n => n.type === 'FunctionDeclaration' && n.id.name === name);
  if (!node) throw Error('Source component not found: ' + name);
  return app.slice(node.start, node.end);
});
const sample = ast.program.body.find(n => n.type === 'VariableDeclaration' && n.declarations.some(d => d.id.name === 'SAMPLE_CV'));
const virtualSource = `import React,{useState,useEffect} from 'react';
import {api,setToken} from './fixtures.js';
import {useT} from '${src.replaceAll('\\', '/')}/i18n.js';
import AssessmentStatus from '${src.replaceAll('\\', '/')}/AssessmentStatus.jsx';
import SkillCredential from '${src.replaceAll('\\', '/')}/SkillCredential.jsx';
${app.slice(sample.start, sample.end)}
${chunks.join('\n')}
export {${names.join(',')},SAMPLE_CV};`;
const bundled = await build({
  entryPoints: [path.join(here, 'actual-ui.jsx')], bundle: true, write: false,
  outfile: path.join(here, 'bundle.js'), format: 'iife', minify: true,
  jsx: 'automatic', define: { 'process.env.NODE_ENV': '"production"' },
  nodePaths: [path.join(root, 'frontend/node_modules')],
  plugins: [{ name: 'offline-source-adapter', setup(b) {
    b.onResolve({ filter: /extracted-ui\.jsx$/ }, () => ({ path: 'extracted-ui', namespace: 'source-extract' }));
    b.onLoad({ filter: /.*/, namespace: 'source-extract' }, () => ({ contents: virtualSource, loader: 'jsx', resolveDir: here }));
    b.onResolve({ filter: /(?:^|\/)api\.js$/ }, () => ({ path: path.join(here, 'fixtures.js') }));
  }}],
});
const js = bundled.outputFiles.find(f => f.path.endsWith('.js')).text;
const bundleCss = bundled.outputFiles.find(f => f.path.endsWith('.css'))?.text || '';
const old = read(path.join(root, 'demo/skillbridge-60s-demo.html'));
const base = old.slice(old.indexOf('<script>') + 8, old.indexOf('const stage=document'));
const simCss = old.slice(old.indexOf('/* --- simulation shell'), old.indexOf('</style>'));
let body = old.slice(old.indexOf('<body>') + 6, old.indexOf('<script>'));
body = body.replace('<div id="progress"></div>', '<div id="progress" role="progressbar" aria-label="Demonstration progress" aria-valuemin="0" aria-valuemax="60" aria-valuenow="0"></div><span id="mock-badge">MOCK · OFFLINE DEMO</span>');
body = body.replace(/86/g, '76').replace(/78%/g, '50%').replace(/87/g, '100');
// The legacy report is an inspection shell, not a claimed new confidence metric.
body = body.replace('94% confidence · deterministic draft', 'Stored-rubric draft · human decision required');
body = body.replace('15 Nov 2026', '18 Nov 2026').replace('16 Nov 2026', '18 Nov 2026');
const cssFiles = ['styles.css', 'workspace.css', 'assessment.css', 'avatar.css', 'initial-exam-setup.css', 'exam-room.css', 'proctoring.css'];
const css = cssFiles.map(f => `/* SOURCE: frontend/src/${f} */\n${read(path.join(src, f))}`).join('\n');
const escapeScript = s => s.replace(/<\/script/gi, '<\\/script');
const html = `<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><meta name="color-scheme" content="light"><meta http-equiv="Content-Security-Policy" content="default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; img-src data:; font-src data:; connect-src 'none'; media-src 'none'; base-uri 'none'; form-action 'none'"><title>TalentForge · Silent 60-second demonstration · MOCK</title><style>${css}\n${bundleCss}\n${simCss}\n${read(path.join(here, 'presentation.css'))}</style></head><body>${body}<script>${escapeScript(base)}</script><script>${escapeScript(js)}</script><script>${escapeScript(read(path.join(here, 'presentation.js')))}</script></body></html>`;
fs.writeFileSync(path.join(here, 'skillbridge-60s-demo.html'), html);
console.log(`Built standalone HTML: ${(Buffer.byteLength(html) / 1024).toFixed(0)} KB; ${names.length} source-extracted functions + native Copilot/MCP/credential components.`);

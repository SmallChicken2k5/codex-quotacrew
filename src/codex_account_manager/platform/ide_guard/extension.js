'use strict';

const fs = require('fs');
const path = require('path');
const vscode = require('vscode');

// Only answer a local readiness query. Never accept commands or read document contents.
function readiness() {
    const { workspace, window, debug, tasks, env } = vscode;
    const folders = workspace.workspaceFolders || [];
    if (!workspace.isTrusted || env.remoteName || workspace.workspaceFile ||
        folders.length !== 1 || folders[0].uri.scheme !== 'file') {
        return { blocked: 'workspace' };
    }
    if (workspace.textDocuments.some(d => d.isDirty) ||
        workspace.notebookDocuments.some(d => d.isDirty) ||
        window.tabGroups.all.some(g => g.tabs.some(t => t.isDirty))) {
        return { blocked: 'dirty' };
    }
    if (window.terminals.length || debug.activeDebugSession || tasks.taskExecutions.length) {
        return { blocked: 'tasks' };
    }
    return { folder: folders[0].uri.fsPath };
}

exports.activate = context => {
    const dir = context.globalStorageUri.fsPath;
    fs.mkdirSync(dir, { recursive: true });
    const watcher = fs.watch(dir, (_, name) => {
        if (!/^check-[0-9a-f]{32}$/.test(name)) return;
        const file = path.join(dir, name);
        try {
            if (!fs.existsSync(file)) return;
            const status = { pid: process.pid, ...readiness() };
            fs.writeFileSync(file + '.json', JSON.stringify(status), { flag: 'wx' });
        } catch {
            // Duplicate filesystem event or expired request. The caller fails closed.
        }
    });
    context.subscriptions.push({ dispose: () => watcher.close() });
};

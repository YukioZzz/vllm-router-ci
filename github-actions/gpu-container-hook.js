// Actions requires a JavaScript entry point. Admission uses the Python lease
// runtime; the pinned native Docker hook still owns container work.
const { spawn } = require('node:child_process');
const { resolve } = require('node:path');
const child = spawn('python3', [resolve(__dirname, '../shared/actions_job.py'), process.execPath], {
  stdio: 'inherit',
});
for (const signal of ['SIGTERM', 'SIGINT', 'SIGHUP']) {
  process.on(signal, () => child.kill(signal));
}
child.on('error', () => process.exit(1));
child.on('exit', (code) => process.exit(code === null ? 1 : code));

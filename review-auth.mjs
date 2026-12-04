// Trusted launcher. Select the review credential before entering the mount namespace.
import { constants, closeSync, fstatSync, openSync, readFileSync, realpathSync } from 'node:fs'
import { createRequire } from 'node:module'
import { isAbsolute, join, relative, sep } from 'node:path'
import { pathToFileURL } from 'node:url'
import { parseEnv } from 'node:util'

const [entry, workspace, program, ...args] = process.argv.slice(2)
const dshHome = process.env.DSH_HOME
const keyName = 'DEEPSEEK_API_KEY'
const routes = ['DEEPSEEK_BASE_URL', 'DEEPSEEK_SEARCH_BASE_URL', 'HTTP_PROXY', 'HTTPS_PROXY',
  'ALL_PROXY', 'NO_PROXY', 'http_proxy', 'https_proxy', 'all_proxy', 'no_proxy']

function readInput(path, { privateStore = false, project = false } = {}) {
  let fd
  try {
    fd = openSync(path, constants.O_RDONLY | constants.O_NONBLOCK)
  } catch (error) {
    if (error.code === 'ENOENT') return ''
    throw error
  }
  try {
    const info = fstatSync(fd)
    if (!info.isFile()) throw new Error('Expected a regular credential input')
    if (privateStore && (info.uid !== process.getuid() || (info.mode & 0o077) !== 0)) {
      throw new Error('Unsafe credential store permissions')
    }
    if (project) {
      const target = relative(workspace, realpathSync(`/proc/self/fd/${fd}`))
      if (target === '..' || target.startsWith('..' + sep) || isAbsolute(target)) return ''
    }
    return readFileSync(fd, 'utf8')
  } finally {
    closeSync(fd)
  }
}

try {
  const env = { ...process.env }
  const store = join(dshHome, '.credentials.yaml')
  const text = readInput(store, { privateStore: true })
  let saved
  if (text) {
    const installed = createRequire(realpathSync(entry))
    const parser = await import(pathToFileURL(installed.resolve('@deepseek-ai/dsh-credentials-local')))
    const document = parser.parseCredentialsDocument(parser.renderFlatLayoutMigration(text) ?? text, store)
    saved = document.refs.get(keyName)
  }
  const homeSettings = parseEnv(readInput(join(dshHome, '.env')))
  env[keyName] = saved || env[keyName] || parseEnv(readInput(join(workspace, '.env'), { project: true }))[keyName]
    || homeSettings[keyName] || ''
  if (!env[keyName]) throw new Error('Missing review credential')
  for (const name of routes) {
    if (env[name] === undefined && homeSettings[name]) env[name] = homeSettings[name]
  }
  // No credential in argv, a temporary file, or an output pipe. exec preserves ACP stdio.
  process.execve(program, [program, ...args], env)
} catch {
  // Parser and filesystem errors may contain values from the source document.
  process.stderr.write('Unable to prepare DeepSeek authentication. Check DEEPSEEK_API_KEY and the DSH credential file and its permissions.\n')
  process.exitCode = 1
}

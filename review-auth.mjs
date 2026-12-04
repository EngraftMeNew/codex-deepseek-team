// Trusted launcher. Select the review credential before entering the mount namespace.
import { appendFileSync, constants, closeSync, fstatSync, openSync, readFileSync, realpathSync } from 'node:fs'
import { createRequire } from 'node:module'
import { isAbsolute, join, relative, sep } from 'node:path'
import { pathToFileURL } from 'node:url'
import { parseEnv } from 'node:util'

const [entry, workspace, program, ...args] = process.argv.slice(2)
const dshHome = process.env.DSH_HOME
const keyName = 'DEEPSEEK_API_KEY'
const diagnosticLog = process.env.WSL_TEAM_SETUP_LOG
class AuthDiagnostic extends Error {}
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
    if (!info.isFile()) throw new AuthDiagnostic('A DeepSeek credential input must be a regular file.')
    if (privateStore && (info.uid !== process.getuid() || (info.mode & 0o077) !== 0)) {
      throw new AuthDiagnostic('Check the owner and private permissions of the DSH credential store.')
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
    try {
      const document = parser.parseCredentialsDocument(parser.renderFlatLayoutMigration(text) ?? text, store)
      saved = document.refs.get(keyName)
    } catch {
      throw new AuthDiagnostic('The DSH credential store could not be parsed.')
    }
  }
  const homeSettings = parseEnv(readInput(join(dshHome, '.env')))
  env[keyName] = saved || env[keyName] || parseEnv(readInput(join(workspace, '.env'), { project: true }))[keyName]
    || homeSettings[keyName] || ''
  if (!env[keyName]) throw new AuthDiagnostic('DEEPSEEK_API_KEY is missing from the configured sources.')
  for (const name of routes) {
    if (env[name] === undefined && homeSettings[name]) env[name] = homeSettings[name]
  }
  // No credential in argv, a temporary file, or an output pipe. exec preserves ACP stdio.
  process.execve(program, [program, ...args], env)
} catch (error) {
  // Never format parser errors, filesystem errors, credential values or provider stderr.
  const reason = error instanceof AuthDiagnostic ? error.message : 'Check credential input access and the review launcher.'
  const message = `Unable to prepare DeepSeek authentication. ${reason}\n`
  if (diagnosticLog) {
    try { appendFileSync(diagnosticLog, message, { mode: 0o600 }) }
    catch { process.stderr.write(message) }
  } else {
    process.stderr.write(message)
  }
  process.exitCode = 1
}

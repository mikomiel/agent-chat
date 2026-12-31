// Copies of a package for tests that choose its worker program: lib/native of a copy holds that one only, whatever the
// checkout has built.
import { cpSync, existsSync, mkdirSync, mkdtempSync, realpathSync, rmSync, writeFileSync } from "node:fs"
import { machine, tmpdir, type } from "node:os"
import { dirname, join } from "node:path"
import { fileURLToPath } from "node:url"

const PROGRAM = `sessionyard-session-${type()}-${machine()}`
const source = name => fileURLToPath(new URL(`../${name}`, import.meta.url))

// The program that this checkout has built for the package. A missing one is a failure, not a skip.
export function builtProgram(name) {
  const program = join(source(name), "lib", "native", PROGRAM)
  if (existsSync(program)) return program
  throw new Error("build the worker program first: python3 scripts/check_release_artifacts.py --build-native")
}

// Copies the package without its tests and programs. Returns the path at which the copy looks for its program.
export function copyPackage(name, directory) {
  const leftOut = [join(source(name), "test"), join(source(name), "lib", "native")]
  cpSync(source(name), directory, { recursive: true, filter: path => !leftOut.includes(path) })
  mkdirSync(join(directory, "lib", "native"))
  return join(directory, "lib", "native", PROGRAM)
}

// One copy for a whole test file, with a CommonJS script as its worker. It goes when the test process ends.
export function packageWithWorker(name, script) {
  const root = realpathSync(mkdtempSync(join(tmpdir(), "acp-")))
  process.once("exit", () => rmSync(root, { recursive: true, force: true }))
  const program = copyPackage(name, join(root, "package"))
  writeFileSync(join(dirname(program), "package.json"), '{"type":"commonjs"}')
  writeFileSync(program, script, { mode: 0o755 })
  return join(root, "package")
}

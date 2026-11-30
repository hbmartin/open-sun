import { spawnSync } from "node:child_process"
import { fileURLToPath } from "node:url"

const repository = fileURLToPath(new URL("../", import.meta.url))
const scripts = fileURLToPath(new URL("../scripts/", import.meta.url))

export function pythonContractOutput(home: string): string {
  const executable = process.env["PYTHON"] ?? "python3"
  const options = {
    cwd: repository,
    encoding: "utf8" as const,
    env: { ...process.env, HOME: home },
  }
  const version = spawnSync(
    executable,
    [
      "-B",
      "-c",
      "import sys; print(sys.version.split()[0]); sys.exit(0 if sys.version_info >= (3, 12) else 1)",
    ],
    { ...options, timeout: 5000 },
  )
  if (version.error || version.status !== 0) {
    throw new Error(
      `Python 3.12+ is required for the forecast contract test. Set PYTHON to a compatible executable. ${executable}: ${version.error?.message ?? ""} ${version.stdout ?? ""} ${version.stderr ?? ""}`,
    )
  }
  const result = spawnSync(
    executable,
    [
      "-B",
      "-c",
      "import sys,json; sys.path.insert(0,sys.argv[1]); from test_publish_contract import prepared_contract_cases; print(json.dumps(prepared_contract_cases()))",
      scripts,
    ],
    { ...options, timeout: 10000 },
  )
  if (result.error || result.status !== 0) {
    throw new Error(
      `Python forecast contract preparation failed: ${result.error?.message ?? ""} ${result.stderr ?? ""} ${result.stdout ?? ""}`,
    )
  }
  return result.stdout
}

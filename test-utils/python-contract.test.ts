import { spawnSync } from "node:child_process"
import path from "node:path"
import { afterEach, describe, expect, it, vi } from "vitest"
import { pythonContractOutput } from "./python-contract"

vi.mock("node:child_process", () => ({ spawnSync: vi.fn() }))

const spawn = vi.mocked(spawnSync)
const success = {
  status: 0,
  stdout: "[]",
  stderr: "",
  pid: 1,
  output: [] as string[],
  signal: null,
}

afterEach(() => {
  vi.unstubAllEnvs()
  vi.resetAllMocks()
})

describe("Python contract subprocess", () => {
  it.each([undefined, ""])("defaults PYTHON=%s to python3", (value) => {
    vi.stubEnv("PYTHON", value)
    spawn.mockReturnValue(success)
    expect(pythonContractOutput("/isolated/home")).toBe("[]")
    expect(spawn.mock.calls.map(([executable]) => executable)).toEqual(["python3", "python3"])
  })
  it("uses an explicit executable and absolute paths with an isolated home", () => {
    vi.stubEnv("PYTHON", "/compatible Python/python3")
    spawn.mockReturnValue(success)
    expect(pythonContractOutput("/isolated/home")).toBe("[]")
    expect(spawn).toHaveBeenCalledTimes(2)
    for (const [executable, , options] of spawn.mock.calls) {
      expect(executable).toBe("/compatible Python/python3")
      expect(path.isAbsolute(options!.cwd as string)).toBe(true)
      expect(options!.env!["HOME"]).toBe("/isolated/home")
    }
    const [, args, options] = spawn.mock.calls[1]
    expect(path.isAbsolute((args as string[])[3])).toBe(true)
    expect(options!.timeout).toBe(10000)
    expect(spawn.mock.calls[0][2]!.timeout).toBe(5000)
  })

  it.each([
    { status: 1, stdout: "3.9.6" },
    { status: null, error: new Error("ENOENT") },
    { status: null, error: new Error("ETIMEDOUT") },
  ])("explains unsupported or unavailable interpreters: %j", (failure) => {
    spawn.mockReturnValue({ ...success, ...failure })
    expect(() => pythonContractOutput("/isolated/home")).toThrow(/Python 3\.12\+.*Set PYTHON/u)
    expect(spawn).toHaveBeenCalledTimes(1)
  })

  it("preserves preparation errors after a successful version check", () => {
    spawn
      .mockReturnValueOnce(success)
      .mockReturnValueOnce({ ...success, status: 1, stderr: "preparation broke" })
    expect(() => pythonContractOutput("/isolated/home")).toThrow(/preparation broke/u)
  })
})

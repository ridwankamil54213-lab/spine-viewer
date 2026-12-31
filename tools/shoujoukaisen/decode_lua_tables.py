#!/usr/bin/env python3
"""Decrypt Shoujou Kaisen script0..8.asset (XOR ZIP) and dump key Lua 5.3 tables to JSON."""
import io
import json
import os
import subprocess
import sys
import zipfile

RAW_DIR = "/srv/spine-assets/shoujoukaisen/analysis/raw"
LUA_DIR = "/srv/spine-assets/shoujoukaisen/analysis/lua"
OUT_DIR = "/srv/spine-assets/shoujoukaisen/analysis/tables"
KEY = b"645094ac7byeKterces"

TARGET_TABLES = [
    "table_Hero.lua",
    "table_ArtResource.lua",
    "table_HeroCommon.lua",
    "table_HeroSkin.lua",
    "table_HeroSpineReplace.lua",
    "table_HeroTxtCommon.lua",
    "table_BathSkin.lua",
    "table_MarryLive2dRes.lua",
    "table_MarryAction.lua",
    "table_MarryActionCommon.lua",
    "table_MarryHero.lua",
    "table_MarryHeroCommon.lua",
    "table_MarryHero_JP.lua",
    "table_Music.lua",
    "table_FavorHeroTRS.lua",
    "table_txt_h_jp.lua",
    "table_txt_hs_jp.lua",
    "table_txt_jp.lua",
]

LOGIC_FILES = [
    "HeroSpine.lua",
    "ClickHeroSpine.lua",
    "SoundUtil.lua",
    "Live2dAnimation.lua",
    "SpineAKSoundListener.lua",
    "HeroConfigUtil.lua",
    "MarryConfigUtil.lua",
]

LUA_DUMPER = r"""
local target_path = arg[1]
local out_path = arg[2]

-- Stub global Config helpers / ExcelTableInject
local function make_dummy()
  local t = {}
  setmetatable(t, {
    __index = function(self, k)
      if k == "Inject" then return function(tbl) return tbl end end
      return function(...) return nil end
    end,
    __call = function(...) return nil end,
  })
  return t
end

local orig_require = require
package.preload["Config.ExcelTableInject"] = function()
  return { Inject = function(t) return t end }
end
package.preload["ExcelTableInject"] = function()
  return { Inject = function(t) return t end }
end
_G.require = function(name)
  local ok, res = pcall(orig_require, name)
  if ok then return res end
  return make_dummy()
end

-- Helper for Lua tables referencing localization/common globals
_G.isDebug = false
_G.UNITY_EDITOR = false
_G.CS = make_dummy()
_G.AppConst = make_dummy()

local chunk, err = loadfile(target_path)
if not chunk then
  io.stderr:write("LOADERR: " .. tostring(err) .. "\n")
  os.exit(2)
end

local ok, val = pcall(chunk)
if not ok then
  io.stderr:write("RUNERR: " .. tostring(val) .. "\n")
  os.exit(3)
end

-- Minimal JSON encoder handling UTF-8, numbers, mixed/sparse tables, cycles
local function esc_str(s)
  s = tostring(s)
  s = s:gsub('\\', '\\\\')
  s = s:gsub('"', '\\"')
  s = s:gsub('\b', '\\b')
  s = s:gsub('\f', '\\f')
  s = s:gsub('\n', '\\n')
  s = s:gsub('\r', '\\r')
  s = s:gsub('\t', '\\t')
  s = s:gsub('[%z\1-\31]', function(c)
    return string.format('\\u%04x', string.byte(c))
  end)
  return '"' .. s .. '"'
end

local function is_array(t)
  local max_i = 0
  local count = 0
  for k, _ in pairs(t) do
    if type(k) ~= "number" or k < 1 or math.floor(k) ~= k then
      return false
    end
    if k > max_i then max_i = k end
    count = count + 1
  end
  if count == 0 then return true end
  return max_i == count
end

local function encode(v, seen, depth)
  local tv = type(v)
  if v == nil then return "null" end
  if tv == "boolean" then return v and "true" or "false" end
  if tv == "number" then
    if v ~= v or v == math.huge or v == -math.huge then return "null" end
    if math.type and math.type(v) == "integer" then
      return string.format("%d", v)
    end
    return string.format("%.14g", v)
  end
  if tv == "string" then return esc_str(v) end
  if tv ~= "table" then return esc_str("<" .. tv .. ">") end
  if depth > 24 then return '"<max_depth>"' end
  if seen[v] then return '"<cycle>"' end
  seen[v] = true
  local parts = {}
  if is_array(v) then
    for i = 1, #v do
      parts[i] = encode(v[i], seen, depth + 1)
    end
    seen[v] = nil
    return "[" .. table.concat(parts, ",") .. "]"
  else
    -- Sort keys deterministically
    local keys = {}
    for k, _ in pairs(v) do
      keys[#keys + 1] = k
    end
    table.sort(keys, function(a, b)
      return tostring(a) < tostring(b)
    end)
    for i = 1, #keys do
      local k = keys[i]
      parts[i] = esc_str(tostring(k)) .. ":" .. encode(v[k], seen, depth + 1)
    end
    seen[v] = nil
    return "{" .. table.concat(parts, ",") .. "}"
  end
end

local f = assert(io.open(out_path, "wb"))
f:write(encode(val, {}, 0))
f:close()
"""


def xor_decrypt(buf: bytes) -> bytes:
    rep = (KEY * (len(buf) // len(KEY) + 1))[:len(buf)]
    return (int.from_bytes(buf, "big") ^ int.from_bytes(rep, "big")).to_bytes(len(buf), "big")


def extract_lua_files():
    os.makedirs(LUA_DIR, exist_ok=True)
    want = set(TARGET_TABLES + LOGIC_FILES)
    found = {}
    for i in range(9):
        p = os.path.join(RAW_DIR, f"script{i}.asset")
        if not os.path.isfile(p):
            continue
        zf = zipfile.ZipFile(io.BytesIO(xor_decrypt(open(p, "rb").read())))
        for name in zf.namelist():
            if name in want:
                out_p = os.path.join(LUA_DIR, name)
                with open(out_p, "wb") as fp:
                    fp.write(zf.read(name))
                found[name] = (i, out_p)
    missing = sorted(want - set(found))
    print(f"Extracted {len(found)}/{len(want)} Lua files to {LUA_DIR}")
    if missing:
        print("Missing Lua files:", missing)
    return found


def dump_tables(found):
    os.makedirs(OUT_DIR, exist_ok=True)
    dumper_path = os.path.join(LUA_DIR, "_dump.lua")
    with open(dumper_path, "w", encoding="utf-8") as fp:
        fp.write(LUA_DUMPER)

    results = {}
    for fn in TARGET_TABLES:
        if fn not in found:
            continue
        _, lp = found[fn]
        out_json = os.path.join(OUT_DIR, fn.replace(".lua", ".json"))
        r = subprocess.run(["lua5.3", dumper_path, lp, out_json], capture_output=True, text=True)
        if r.returncode != 0:
            print(f"  FAIL {fn}: rc={r.returncode} {r.stderr.strip()[:260]}")
            results[fn] = {"ok": False, "err": r.stderr.strip()[:260]}
            continue
        sz = os.path.getsize(out_json)
        try:
            data = json.load(open(out_json, encoding="utf-8"))
            n = len(data) if isinstance(data, (dict, list)) else 1
        except Exception as e:
            print(f"  JSON ERR {fn}: {e}")
            results[fn] = {"ok": False, "err": str(e)}
            continue
        print(f"  OK   {fn:30s} {sz/1024:8.1f} KB  entries={n}")
        results[fn] = {"ok": True, "size": sz, "entries": n}

    # Print quick samples of key tables
    for fn in ("table_Hero.json", "table_MarryLive2dRes.json", "table_MarryAction.json", "table_MarryHero_JP.json", "table_Music.json"):
        jp = os.path.join(OUT_DIR, fn)
        if not os.path.isfile(jp):
            continue
        obj = json.load(open(jp, encoding="utf-8"))
        print(f"\n--- Sample {fn} ---")
        if isinstance(obj, dict):
            for k in list(obj.keys())[:3]:
                print(f"  {k}: {json.dumps(obj[k], ensure_ascii=False)[:350]}")
        elif isinstance(obj, list):
            for item in obj[:2]:
                print(f"  {json.dumps(item, ensure_ascii=False)[:350]}")
    return results


def main():
    found = extract_lua_files()
    res = dump_tables(found)
    fails = [k for k, v in res.items() if not v["ok"]]
    if fails:
        print(f"\nWARNING: {len(fails)} tables failed: {fails}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())

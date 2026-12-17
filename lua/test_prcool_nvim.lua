-- Tests for the Neovim plugin. They need neither a network nor GitHub, and
-- they neither read nor change your real list. Run in this directory:
--
--     TZ=UTC nvim --headless -u NONE -l test_prcool_nvim.lua
-- Written by Claude Sonnet 5.5
assert(os.getenv("TZ") == "UTC", "start the tests with TZ=UTC")
package.path = "./lua/?.lua;" .. package.path
local prcool = require("prcool")

local function equal(actual, expected, what)
  if not vim.deep_equal(actual, expected) then
    error(("%s:\n  expected %s\n  got      %s"):format(
      what, vim.inspect(expected), vim.inspect(actual)), 2)
  end
end

local function entry(number, fields)
  return vim.tbl_extend("force", {
    repo = "acme/app", number = number, title = "Change " .. number,
    url = "https://github.com/acme/app/pull/" .. number, author = "alice", draft = false,
    action = "review", reasons = { "requested personally" },
    since = "2026-12-17T09:00:00Z", detail = "",
  }, fields or {})
end

--- Writes entries as prcool would and returns the path of the file.
local function write(directory, entries, fields)
  vim.fn.mkdir(directory .. "/prcool", "p")
  local path = directory .. "/prcool/state.json"
  local file = assert(io.open(path, "w"))
  file:write(vim.json.encode(vim.tbl_extend("force", {
    format = 1, login = "octo", synced_at = "2026-12-17T11:00:00Z",
    entries = entries, warnings = {},
  }, fields or {})))
  file:close()
  return path
end

local now = prcool.epoch("2026-12-17T12:00:00Z")
local directory = vim.fn.tempname()

-- times
equal(prcool.epoch("1970-01-01T00:00:00Z"), 0, "epoch start")
equal(prcool.epoch("2000-03-01T00:00:01Z"), 951868801, "day after a leap day")
equal(prcool.epoch("nonsense"), nil, "bad time")
equal(prcool.age(now - 59 * 60, now), "59m", "minutes")
equal(prcool.age(now - 3 * 3600, now), "3h", "hours")
equal(prcool.age(now - 400 * 86400, now), "1y", "years")
for since, heading in pairs({
  ["2026-12-17T00:00:00Z"] = "Today",
  ["2026-12-16T23:59:00Z"] = "Yesterday",
  ["2026-12-14T08:00:00Z"] = "Monday 14 December",
  ["2026-12-02T08:00:00Z"] = "Earlier in December 2026",
  ["2026-11-20T08:00:00Z"] = "November 2026",
}) do
  equal(prcool.date_heading(prcool.epoch(since), now), heading, since)
end

-- saved list
equal(prcool.load(directory .. "/missing"), nil, "missing file")
equal(prcool.load(write(directory, {}, { format = 99 })), nil, "other format")
equal(prcool.load(write(directory, { entry(1, { since = "x" }) })), nil, "bad entry")
local path = write(directory, {
  entry(1, { since = "2026-12-16T09:00:00Z", reasons = { "code owner via @acme/core", "requested personally" } }),
  entry(2, { repo = "Beta/b", action = "changes", reasons = { "author" }, detail = "by @bob" }),
  entry(3, { action = "new kind", reasons = { "assignee" }, title = "漢字", draft = true }),
})
local saved = assert(prcool.load(path))

-- groups
local function groups(view)
  return vim.tbl_map(function(group)
    local numbers = vim.tbl_map(function(item) return item.number end, group.entries)
    return { group.heading, numbers }
  end, prcool.group(saved.entries, view, now))
end
equal(groups("date"), { { "Today", { 3, 2 } }, { "Yesterday", { 1 } } }, "by date")
equal(groups("repo"), { { "acme/app", { 3, 1 } }, { "Beta/b", { 2 } } }, "by repository")
equal(groups("action"), { { "Review requested", { 1 } }, { "Changes requested", { 2 } },
  { "new kind", { 3 } } }, "by action")
equal(groups("why"), { { "Code owner via @acme/core", { 1 } }, { "Requested personally", { 1 } },
  { "Author", { 2 } }, { "Assignee", { 3 } } }, "by reason")

-- colours and text
equal(prcool.kcool(0), { 33, 255, 255 }, "cyan end")
equal(prcool.kcool(0.5), { 86, 88, 208 }, "middle")
equal(prcool.kcool(1), { 227, 0, 231 }, "magenta end")
for _, background in ipairs({ { 30, 30, 36 }, { 255, 255, 255 } }) do
  for step = 0, 20 do
    local ink = prcool.readable(prcool.kcool(step / 20), background)
    assert(prcool.contrast(ink, background) >= 4.5, "unreadable colour " .. step)
  end
end
for width = 1, 12 do
  for _, text in ipairs({ "short", "a much longer text", "漢字漢字漢字" }) do
    equal(vim.api.nvim_strwidth(prcool.fit(text, width)), width, "width of " .. text)
  end
end

-- the window
vim.env.XDG_STATE_HOME = directory
prcool.setup({ interval = 0, command = { "false" } })
vim.cmd("Prcool")
local window, buffer = vim.api.nvim_get_current_win(), vim.api.nvim_get_current_buf()
local function content()
  return table.concat(vim.api.nvim_buf_get_lines(buffer, 0, -1, false), "\n")
end
local function press(keys)
  vim.api.nvim_feedkeys(vim.keycode(keys), "xt", false)
end
equal(vim.bo[buffer].modifiable, false, "read-only buffer")
assert(content():find("[1 Date]", 1, true), "date view is shown") -- headings depend on today
assert(content():find("changes requested by @bob", 1, true), "detail is shown")
assert(vim.api.nvim_get_current_line():find("acme/app#3", 1, true), "first entry is selected")

press("3")
assert(content():find("Changes requested  1", 1, true), "key 3 groups by action")
assert(vim.api.nvim_get_current_line():find("acme/app#3", 1, true), "selection is kept")
press("<Tab>")
assert(content():find("Code owner via @acme/core  1", 1, true), "Tab shows the next view")

press("r") -- the command is `false`, which always fails
assert(vim.wait(5000, function()
  return content():find("Sync problem: prcool stopped with code 1", 1, true) ~= nil
end), "a failed synchronisation is reported")
assert(content():find("acme/app#1", 1, true), "the list is kept")

press("q")
equal(vim.api.nvim_win_is_valid(window), false, "q closes the window")
equal(vim.api.nvim_buf_is_valid(buffer), false, "the buffer is gone")

vim.fn.delete(directory, "rf")
print("all Neovim plugin tests passed\n")

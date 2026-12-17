-- Needs Neovim 0.10 or later.

local M = {}

M.options = {
  view = "date",            
  interval = 5,            
  command = { "prcool" },  
}

local FORMAT = 1
local VIEWS = { "date", "repo", "action", "why" }
local TABS = { "Date", "Repo", "Action", "Why" }

local ACTIONS = {
  { "review", "review", "Review requested", 0.00 },
  { "rereview", "re-review", "Re-review: new commits after you requested changes", 0.12 },
  { "changes", "changes requested", "Changes requested", 1.00 },
  { "comments", "open comments", "Unanswered review comments", 0.62 },
  { "conflict", "merge conflict", "Merge conflicts", 0.88 },
  { "checks", "failing checks", "Failing checks", 0.75 },
  { "merge", "ready to merge", "Ready to merge", 0.22 },
  { "mention", "mentioned", "Mentioned, no reply yet", 0.50 },
  { "assigned", "assigned", "Assigned", 0.36 },
}
local REASONS = {
  "code owner", "code owner via ", "requested personally", "requested via ",
  "requested, source not visible", "earlier reviewer", "author", "assignee", "mentioned",
}

local function action_info(key)
  for rank, action in ipairs(ACTIONS) do
    if action[1] == key then
      return { rank = rank, label = action[2], heading = action[3], position = action[4] }
    end
  end
  return { rank = #ACTIONS + 1, label = key, heading = key, position = 0.5 }
end

local function reason_rank(reason)
  for rank, known in ipairs(REASONS) do
    if reason == known or (known:sub(-1) == " " and vim.startswith(reason, known)) then
      return rank
    end
  end
  return #REASONS + 1
end

local DAYS = { "Sunday", "Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday" }
local MONTHS = { "January", "February", "March", "April", "May", "June", "July",
  "August", "September", "October", "November", "December" }

local function day_number(year, month, day)
  if month <= 2 then
    year = year - 1
  end
  local era = math.floor(year / 400)
  local year_of_era = year - era * 400
  local shifted = month > 2 and month - 3 or month + 9 -- March is month 0
  local day_of_year = math.floor((153 * shifted + 2) / 5) + day - 1
  local day_of_era = year_of_era * 365 + math.floor(year_of_era / 4)
    - math.floor(year_of_era / 100) + day_of_year
  return era * 146097 + day_of_era - 719468
end

function M.epoch(iso)
  if type(iso) ~= "string" then
    return nil
  end
  local year, month, day, hour, minute, second =
    iso:match("^(%d+)-(%d+)-(%d+)T(%d+):(%d+):(%d+)")
  if not year then
    return nil
  end
  return day_number(tonumber(year), tonumber(month), tonumber(day)) * 86400
    + tonumber(hour) * 3600 + tonumber(minute) * 60 + tonumber(second)
end

function M.age(epoch, now)
  local minutes = math.max(0, math.floor((now - epoch) / 60))
  if minutes < 60 then
    return ("%dm"):format(minutes)
  elseif minutes < 24 * 60 then
    return ("%dh"):format(math.floor(minutes / 60))
  end
  local days = math.floor(minutes / (24 * 60))
  return days < 365 and ("%dd"):format(days) or ("%dy"):format(math.floor(days / 365))
end

function M.date_heading(epoch, now)
  local day, today = os.date("*t", epoch), os.date("*t", now)
  local days = day_number(today.year, today.month, today.day)
    - day_number(day.year, day.month, day.day)
  if days <= 0 then
    return "Today"
  elseif days == 1 then
    return "Yesterday"
  elseif days < 7 then
    return ("%s %d %s"):format(DAYS[day.wday], day.day, MONTHS[day.month])
  end
  local month = ("%s %d"):format(MONTHS[day.month], day.year)
  local same = day.year == today.year and day.month == today.month
  return same and "Earlier in " .. month or month
end

local function state_path()
  local base = vim.env.XDG_STATE_HOME
  if not base or not vim.startswith(base, "/") then
    base = vim.uv.os_homedir() .. "/.local/state"
  end
  return base .. "/prcool/state.json"
end

function M.load(path)
  local file = io.open(path, "r")
  if not file then
    return nil, "No saved list yet. Press r to synchronise."
  end
  local text = file:read("*a")
  file:close()
  local unusable = "The saved list cannot be read. Press r to synchronise."
  local ok, saved = pcall(vim.json.decode, text, { luanil = { object = true, array = true } })
  if not ok or type(saved) ~= "table" then
    return nil, unusable
  end
  if saved.format ~= FORMAT then
    return nil, "The saved list has another format: prcool and this plugin do not match."
  end
  saved.synced = M.epoch(saved.synced_at)
  if not saved.synced or type(saved.entries) ~= "table" then
    return nil, unusable
  end
  for _, entry in ipairs(saved.entries) do
    entry.epoch = M.epoch(entry.since)
    if not entry.epoch or type(entry.reasons) ~= "table" or #entry.reasons == 0 then
      return nil, unusable
    end
  end
  return saved
end

local function before(first, second)
  for index = 1, #first do
    if first[index] ~= second[index] then
      return first[index] < second[index]
    end
  end
  return false
end

function M.group(entries, view, now)
  local sorted = {}
  for _, entry in ipairs(entries) do
    local first = 0
    if view == "action" then
      first = reason_rank(entry.reasons[1])
    elseif view == "why" then
      first = action_info(entry.action).rank
    end
    table.insert(sorted, {
      entry = entry,
      key = { first, -entry.epoch, entry.repo:lower(), entry.number, action_info(entry.action).rank },
    })
  end
  table.sort(sorted, function(a, b) return before(a.key, b.key) end)

  local groups, by_heading = {}, {}
  local function put(key, heading, entry)
    if not by_heading[heading] then
      by_heading[heading] = { key = { key, heading }, heading = heading, entries = {} }
      table.insert(groups, by_heading[heading])
    end
    table.insert(by_heading[heading].entries, entry)
  end
  for _, item in ipairs(sorted) do
    local entry = item.entry
    if view == "date" then
      put(0, M.date_heading(entry.epoch, now), entry)
    elseif view == "repo" then
      put(entry.repo:lower(), entry.repo, entry)
    elseif view == "action" then
      local info = action_info(entry.action)
      put(info.rank, info.heading, entry)
    else
      for _, reason in ipairs(entry.reasons) do
        put(reason_rank(reason), reason:sub(1, 1):upper() .. reason:sub(2), entry)
      end
    end
  end
  if view ~= "date" then -- dates are in order already
    table.sort(groups, function(a, b) return before(a.key, b.key) end)
  end
  return groups
end

-- shamelessly stolen from CERN's kCool palette 
local KCOOL = {
  { 33, 255, 255 }, { 31, 175, 205 }, { 42, 145, 202 }, { 68, 106, 203 }, { 86, 88, 208 },
  { 111, 55, 205 }, { 141, 15, 203 }, { 172, 0, 206 }, { 227, 0, 231 },
}
local WHITE, BLACK = { 255, 255, 255 }, { 0, 0, 0 }
local STEPS = 20 

local function mix(first, second, amount)
  local mixed = {}
  for i = 1, 3 do
    mixed[i] = math.floor(first[i] + (second[i] - first[i]) * amount + 0.5)
  end
  return mixed
end

function M.kcool(position)
  local place = math.min(math.max(position, 0), 1) * (#KCOOL - 1)
  local index = math.min(math.floor(place), #KCOOL - 2)
  return mix(KCOOL[index + 1], KCOOL[index + 2], place - index)
end

local function luminance(rgb)
  local linear = {}
  for i = 1, 3 do
    local value = rgb[i] / 255
    linear[i] = value <= 0.04045 and value / 12.92 or ((value + 0.055) / 1.055) ^ 2.4
  end
  return 0.2126 * linear[1] + 0.7152 * linear[2] + 0.0722 * linear[3]
end

function M.contrast(first, second)
  local a, b = luminance(first), luminance(second)
  return (math.max(a, b) + 0.05) / (math.min(a, b) + 0.05)
end

function M.readable(rgb, background)
  local target = luminance(background) < 0.18 and WHITE or BLACK
  for step = 0, 20 do
    local blended = mix(rgb, target, step / 20)
    if M.contrast(blended, background) >= 4.5 then
      return blended
    end
  end
  return target
end

local function nearest_256(rgb)
  local levels, code = { 0, 95, 135, 175, 215, 255 }, 0
  for i = 1, 3 do
    local best = 1
    for index, level in ipairs(levels) do
      if math.abs(level - rgb[i]) < math.abs(levels[best] - rgb[i]) then
        best = index
      end
    end
    code = code * 6 + best - 1
  end
  return 16 + code
end

local function background()
  for _, name in ipairs({ "NormalFloat", "Normal" }) do
    local colour = vim.api.nvim_get_hl(0, { name = name, link = false }).bg
    if colour then
      return { math.floor(colour / 65536) % 256, math.floor(colour / 256) % 256, colour % 256 }
    end
  end
  return vim.o.background == "light" and WHITE or { 30, 30, 36 }
end

local function define_colours()
  local back = background()
  local function define(name, rgb, bold)
    rgb = M.readable(rgb, back)
    vim.api.nvim_set_hl(0, name, {
      fg = ("#%02x%02x%02x"):format(rgb[1], rgb[2], rgb[3]),
      ctermfg = nearest_256(rgb),
      bold = bold,
    })
  end
  for step = 0, STEPS do
    define("PrcoolCool" .. step, M.kcool(step / STEPS), false)
    define("PrcoolBold" .. step, M.kcool(step / STEPS), true)
  end
  local dark = luminance(back) < 0.18
  define("PrcoolTitle", dark and mix(M.kcool(0.1), WHITE, 0.6) or mix(M.kcool(0.5), BLACK, 0.55), false)
end

local function colour(position, bold)
  return (bold and "PrcoolBold" or "PrcoolCool") .. math.floor(position * STEPS + 0.5)
end


local width_of = vim.api.nvim_strwidth

function M.fit(text, width)
  if width_of(text) > width then
    local kept, used = {}, 0
    for _, char in ipairs(vim.fn.split(text, "\\zs")) do
      if used + width_of(char) > width - 1 then
        break
      end
      table.insert(kept, char)
      used = used + width_of(char)
    end
    text = table.concat(kept) .. "…"
  end
  return text .. (" "):rep(width - width_of(text))
end

function M.render(view, saved, now, syncing, notice)
  local lines, marks, rows = {}, {}, {}

  local function add(pieces)
    local text = ""
    for _, piece in ipairs(pieces) do
      if piece[2] and piece[1] ~= "" then
        table.insert(marks, { #lines, #text, #text + #piece[1], piece[2] })
      end
      text = text .. piece[1]
    end
    table.insert(lines, text)
  end

  local header = {}
  for index, name in ipairs(TABS) do
    local active = VIEWS[index] == view
    local text = active and ("[%d %s]"):format(index, name) or (" %d %s "):format(index, name)
    table.insert(header, { text .. " ", colour(active and 0 or 0.4, active) })
  end
  local status = syncing and "syncing…" or ""
  if saved then
    local seen, count = {}, 0
    for _, entry in ipairs(saved.entries) do
      local name = entry.repo .. "#" .. entry.number
      if not seen[name] then
        seen[name], count = true, count + 1
      end
    end
    local today = os.date("%Y%m%d", saved.synced) == os.date("%Y%m%d", now)
    local time = os.date(today and "%H:%M" or "%Y-%m-%d %H:%M", saved.synced)
    status = ("%d %s · %s"):format(count, count == 1 and "PR" or "PRs",
      syncing and "syncing…" or "synced " .. time)
  end
  table.insert(header, { "   " .. status, colour(0.4) })
  add(header)
  add({ { notice or "", colour(1) } })

  if not saved then
    return lines, marks, rows
  elseif #saved.entries == 0 then
    add({ { "Nothing needs your attention.", colour(0) } })
    return lines, marks, rows
  end

  local function cells(entry)
    local number = ("#%d"):format(entry.number)
    local info = action_info(entry.action)
    local detail = entry.detail or ""
    return {
      pr = view == "repo" and number or entry.repo .. number,
      action = view == "action" and detail or vim.trim(info.label .. " " .. detail),
      why = view ~= "why" and table.concat(entry.reasons, ", ") or "",
    }
  end
  local limits = { pr = 40, action = 34, why = 40 }
  local widths = { pr = 0, action = 0, why = 0 }
  for _, entry in ipairs(saved.entries) do
    for name, text in pairs(cells(entry)) do
      widths[name] = math.min(limits[name], math.max(widths[name], width_of(text)))
    end
  end

  local groups = M.group(saved.entries, view, now)
  for index, group in ipairs(groups) do
    if index > 1 then
      add({})
    end
    local position = (index - 1) / math.max(1, #groups - 1)
    add({ { group.heading, colour(position, true) },
      { ("  %d"):format(#group.entries), colour(position) } })
    for _, entry in ipairs(group.entries) do
      local texts = cells(entry)
      local pieces = { { ("  %4s  "):format(M.age(entry.epoch, now)), colour(0.12) } }
      for _, column in ipairs({ { "pr", 0.28 }, { "action", action_info(entry.action).position },
        { "why", 0.55 } }) do
        local name, place = column[1], column[2]
        if widths[name] > 0 then
          table.insert(pieces, { M.fit(texts[name], widths[name]) .. "  ", colour(place) })
        end
      end
      table.insert(pieces, { (entry.draft and "[draft] " or "") .. entry.title, "PrcoolTitle" })
      table.insert(pieces, { "  @" .. entry.author, colour(0.4) })
      add(pieces)
      rows[#lines] = entry
    end
  end
  return lines, marks, rows
end


local namespace = vim.api.nvim_create_namespace("prcool")
local ui = { rows = {}, syncing = false } -- also: buffer, window, timer, view, saved, problem, error

local function is_open()
  return ui.window ~= nil and vim.api.nvim_win_is_valid(ui.window)
    and vim.api.nvim_win_get_buf(ui.window) == ui.buffer
end

local function same(first, second)
  return first ~= nil and second ~= nil
    and first.url == second.url and first.action == second.action
end

local function draw()
  if not is_open() then
    return
  end
  local notice = not ui.syncing and ui.problem or nil
  if ui.error then
    notice = "Sync problem: " .. ui.error
  elseif ui.saved and #(ui.saved.warnings or {}) > 0 then
    notice = "List may be incomplete: " .. table.concat(ui.saved.warnings, "; ")
  end
  local line = vim.api.nvim_win_get_cursor(ui.window)[1]
  local selected = ui.rows[line]
  local first_list = next(ui.rows) == nil
  local lines, marks, rows = M.render(ui.view, ui.saved, os.time(), ui.syncing, notice)

  vim.bo[ui.buffer].modifiable = true
  vim.api.nvim_buf_set_lines(ui.buffer, 0, -1, false, lines)
  vim.bo[ui.buffer].modifiable = false
  vim.api.nvim_buf_clear_namespace(ui.buffer, namespace, 0, -1)
  for _, mark in ipairs(marks) do
    vim.api.nvim_buf_set_extmark(ui.buffer, namespace, mark[1], mark[2],
      { end_col = mark[3], hl_group = mark[4] })
  end
  ui.rows = rows

  -- Stay on the same entry while the list changes.
  local target = math.min(line, #lines)
  if (selected or first_list) and not same(rows[target], selected) then
    for number = 1, #lines do
      if rows[number] and (first_list or same(rows[number], selected)) then
        target = number
        break
      end
    end
  end
  vim.api.nvim_win_set_cursor(ui.window, { target, 0 })
end

local function reload()
  local saved, problem = M.load(state_path())
  ui.saved, ui.problem = saved or ui.saved, problem
end

local function sync()
  if ui.syncing then
    return
  end
  local command = vim.list_extend(vim.deepcopy(M.options.command), { "--list" })
  if vim.fn.executable(command[1]) == 0 then
    ui.error = ("'%s' is not installed or not in your PATH"):format(command[1])
    draw()
    return
  end
  ui.syncing = true
  draw()
  vim.system(command, { text = true }, vim.schedule_wrap(function(result)
    ui.syncing, ui.error = false, nil
    if result.code ~= 0 then
      local message = (result.stderr or ""):match("[^\n]+")
      ui.error = message and message:gsub("^prcool: ", "")
        or ("prcool stopped with code %d"):format(result.code)
    end
    reload()
    draw()
  end))
end

local function show(view)
  ui.view = view
  draw()
end

local function next_view(step)
  for index, view in ipairs(VIEWS) do
    if view == ui.view then
      show(VIEWS[(index - 1 + step) % #VIEWS + 1])
      return
    end
  end
end

local function open_in_browser()
  local entry = ui.rows[vim.api.nvim_win_get_cursor(ui.window)[1]]
  if not entry or not vim.startswith(entry.url or "", "https://") then
    return
  end
  local _, problem = vim.ui.open(entry.url)
  if problem then
    vim.notify("prcool: " .. problem, vim.log.levels.ERROR)
  end
end

local function geometry()
  local width = math.max(20, math.floor(vim.o.columns * 0.9))
  local height = math.max(5, math.floor(vim.o.lines * 0.8))
  return {
    relative = "editor",
    width = width,
    height = height,
    col = math.max(0, math.floor((vim.o.columns - width) / 2) - 1),
    row = math.max(0, math.floor((vim.o.lines - height) / 2) - 1),
  }
end

local function set_keys(buffer)
  local function map(key, action, description)
    vim.keymap.set("n", key, action,
      { buffer = buffer, nowait = true, silent = true, desc = "prcool: " .. description })
  end
  map("<CR>", open_in_browser, "open in the browser")
  map("r", sync, "synchronise now")
  map("q", function() vim.api.nvim_win_close(ui.window, true) end, "close")
  map("<Tab>", function() next_view(1) end, "next view")
  map("<S-Tab>", function() next_view(-1) end, "previous view")
  for index, view in ipairs(VIEWS) do
    map(tostring(index), function() show(view) end, "view by " .. view)
  end
end

local function valid_view(view)
  if vim.tbl_contains(VIEWS, view) then
    return true
  end
  vim.notify(("prcool: no view '%s'; use %s"):format(view, table.concat(VIEWS, ", ")),
    vim.log.levels.ERROR)
  return false
end

--- Open the list, or go to it if it is open already.
function M.open(view)
  if view and not valid_view(view) then
    return
  end
  if is_open() then
    vim.api.nvim_set_current_win(ui.window)
    show(view or ui.view)
    return
  end

  ui.view, ui.rows = view or M.options.view, {}
  ui.buffer = vim.api.nvim_create_buf(false, true)
  vim.bo[ui.buffer].bufhidden = "wipe"
  vim.bo[ui.buffer].filetype = "prcool"
  ui.window = vim.api.nvim_open_win(ui.buffer, true, vim.tbl_extend("error", geometry(), {
    style = "minimal",
    border = "rounded",
    title = " prcool ",
    title_pos = "center",
    footer = " Enter open · Tab view · r sync · q close ",
    footer_pos = "center",
  }))
  for name, value in pairs({ cursorline = true, wrap = false }) do
    vim.api.nvim_set_option_value(name, value, { win = ui.window, scope = "local" })
  end
  set_keys(ui.buffer)
  define_colours()

  local events = vim.api.nvim_create_augroup("prcool", { clear = true })
  vim.api.nvim_create_autocmd("ColorScheme", { group = events, callback = define_colours })
  vim.api.nvim_create_autocmd("VimResized", {
    group = events,
    callback = function()
      if is_open() then
        vim.api.nvim_win_set_config(ui.window, geometry())
      end
    end,
  })
  vim.api.nvim_create_autocmd("BufWipeout", {
    group = events,
    buffer = ui.buffer,
    callback = function()
      if ui.timer then
        ui.timer:stop()
        ui.timer:close()
      end
      ui.timer, ui.window, ui.buffer = nil, nil, nil
      vim.api.nvim_clear_autocmds({ group = events })
    end,
  })

  reload()
  draw()
  local seconds = M.options.interval * 60
  if seconds > 0 then
    ui.timer = vim.uv.new_timer()
    ui.timer:start(seconds * 1000, seconds * 1000, vim.schedule_wrap(sync))
    if not ui.saved or os.time() - ui.saved.synced >= seconds then
      sync()
    end
  end
end

--- Set options and create the :Prcool command in nvim.
function M.setup(options)
  M.options = vim.tbl_extend("force", M.options, options or {})
  if not valid_view(M.options.view) then
    M.options.view = "date"
  end
  vim.api.nvim_create_user_command("Prcool", function(call)
    M.open(call.args ~= "" and call.args or nil)
  end, {
    nargs = "?",
    desc = "GitHub pull requests that need you",
    complete = function(typed)
      return vim.tbl_filter(function(view) return vim.startswith(view, typed) end, VIEWS)
    end,
  })
end

return M

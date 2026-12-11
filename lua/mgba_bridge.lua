-- mGBA 0.10.x Non-Blocking TCP Bridge for Pokemon LeafGreen AI
-- Listens on 127.0.0.1:8765 and speaks simple line-delimited commands:
--   PING                         -> PONG <frame>
--   READ <hex_addr> <len>        -> HEX <hex_bytes>
--   READMULTI <a1:l1,a2:l2,...>  -> MULTI <hex1>,<hex2>,...
--   KEYS <mask> <hold> <release> -> OK
--   CLEARKEYS                    -> OK
--   SCREENSHOT <path>            -> OK
--   SAVESTATE <path>             -> OK
--   LOADSTATE <path>             -> OK
--   STATUS                       -> FRAME <frame> BUSY <0|1> QUEUE <n>

local HOST = "127.0.0.1"
local PORT = 8765

local server = nil
local clients = {}
local client_buffers = {}
local input_queue = {}
local current_action = nil

local function to_hex(str)
    return (str:gsub(".", function(c)
        return string.format("%02x", string.byte(c))
    end))
end

local function handle_command(client, line)
    line = line:gsub("\r$", "")
    if line == "" then return end

    local cmd, rest = line:match("^(%S+)%s*(.*)$")
    if not cmd then return end

    if cmd == "PING" then
        client:send("PONG " .. tostring(emu:currentFrame()) .. "\n")

    elseif cmd == "STATUS" then
        local busy = (current_action ~= nil or #input_queue > 0) and 1 or 0
        client:send(string.format("FRAME %d BUSY %d QUEUE %d\n", emu:currentFrame(), busy, #input_queue))

    elseif cmd == "READ" then
        local addr_s, len_s = rest:match("^(%S+)%s+(%S+)$")
        local addr = tonumber(addr_s)
        local len = tonumber(len_s)
        if addr and len and len > 0 and len <= 65536 then
            local data = emu:readRange(addr, len)
            client:send("HEX " .. to_hex(data) .. "\n")
        else
            client:send("ERR bad READ args\n")
        end

    elseif cmd == "READMULTI" then
        local parts = {}
        for pair in rest:gmatch("[^,]+") do
            local addr_s, len_s = pair:match("^([^:]+):(.+)$")
            local addr = tonumber(addr_s)
            local len = tonumber(len_s)
            if addr and len and len > 0 and len <= 65536 then
                table.insert(parts, to_hex(emu:readRange(addr, len)))
            else
                table.insert(parts, "")
            end
        end
        client:send("MULTI " .. table.concat(parts, ",") .. "\n")

    elseif cmd == "KEYS" then
        local mask_s, hold_s, rel_s = rest:match("^(%S+)%s+(%S+)%s+(%S+)$")
        local mask = tonumber(mask_s)
        local hold = tonumber(hold_s)
        local rel = tonumber(rel_s)
        if mask and hold and rel then
            table.insert(input_queue, { mask = mask, hold = hold, release = rel })
            client:send("OK\n")
        else
            client:send("ERR bad KEYS args\n")
        end

    elseif cmd == "CLEARKEYS" then
        input_queue = {}
        current_action = nil
        emu:setKeys(0)
        client:send("OK\n")

    elseif cmd == "SCREENSHOT" then
        if rest and #rest > 0 then
            emu:screenshot(rest)
            client:send("OK\n")
        else
            client:send("ERR missing path\n")
        end

    elseif cmd == "SAVESTATE" then
        if rest and #rest > 0 then
            local ok = emu:saveStateFile(rest, 31)
            if ok then
                client:send("OK\n")
            else
                client:send("ERR saveStateFile failed\n")
            end
        else
            client:send("ERR missing path\n")
        end

    elseif cmd == "LOADSTATE" then
        if rest and #rest > 0 then
            local ok = emu:loadStateFile(rest, 29)
            if ok then
                client:send("OK\n")
            else
                client:send("ERR loadStateFile failed\n")
            end
        else
            client:send("ERR missing path\n")
        end

    else
        client:send("ERR unknown cmd " .. cmd .. "\n")
    end
end

local function remove_client(id)
    local c = clients[id]
    if c then
        pcall(function() c:close() end)
    end
    clients[id] = nil
    client_buffers[id] = nil
end

local function on_client_received(id)
    local c = clients[id]
    if not c then return end
    while true do
        local chunk, err = c:receive(4096)
        if chunk and #chunk > 0 then
            client_buffers[id] = (client_buffers[id] or "") .. chunk
            while true do
                local nl = client_buffers[id]:find("\n", 1, true)
                if not nl then break end
                local line = client_buffers[id]:sub(1, nl - 1)
                client_buffers[id] = client_buffers[id]:sub(nl + 1)
                local ok, perr = pcall(handle_command, c, line)
                if not ok then
                    pcall(function() c:send("ERR " .. tostring(perr) .. "\n") end)
                end
            end
        else
            if err ~= socket.ERRORS.AGAIN then
                remove_client(id)
            end
            break
        end
    end
end

local next_id = 1
local function on_server_accept()
    while true do
        local c, err = server:accept()
        if not c then
            break
        end
        local id = next_id
        next_id = next_id + 1
        clients[id] = c
        client_buffers[id] = ""
        c:add("received", function() on_client_received(id) end)
        c:add("error", function() remove_client(id) end)
    end
end

local function on_frame()
    if current_action == nil and #input_queue > 0 then
        current_action = table.remove(input_queue, 1)
    end

    if current_action ~= nil then
        if current_action.hold > 0 then
            emu:setKeys(current_action.mask)
            current_action.hold = current_action.hold - 1
        elseif current_action.release > 0 then
            emu:setKeys(0)
            current_action.release = current_action.release - 1
        else
            emu:setKeys(0)
            current_action = nil
        end
    end
end

local function start_server()
    local err
    server, err = socket.bind(HOST, PORT)
    if not server then
        console:error("[LeafGreenAI] Failed to bind " .. HOST .. ":" .. PORT .. " - " .. tostring(err))
        return
    end
    local ok, lerr = server:listen()
    if not ok then
        console:error("[LeafGreenAI] Failed to listen: " .. tostring(lerr))
        return
    end
    server:add("received", on_server_accept)
    callbacks:add("frame", on_frame)
    console:log("[LeafGreenAI] TCP bridge listening on " .. HOST .. ":" .. PORT)
end

start_server()

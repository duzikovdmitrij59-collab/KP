on stateText(v)
    tell application "UTM"
        set s to status of v
        if s is stopped then return "stopped"
        if s is starting then return "starting"
        if s is started then return "started"
        if s is paused then return "paused"
        if s is pausing then return "pausing"
        if s is resuming then return "resuming"
        if s is stopping then return "stopping"
        return "unavailable"
    end tell
end stateText

on row(v)
    tell application "UTM"
        set c to configuration of v
        set b to "other"
        set accelerated to "unknown"
        if backend of v is qemu then
            set b to "qemu"
            set accelerated to "false"
            if hypervisor of c then set accelerated to "true"
        end if
        return (id of v) & tab & (name of v) & tab & (my stateText(v)) & tab & ((memory of c) as text) & tab & ((cpu cores of c) as text) & tab & b & tab & accelerated
    end tell
end row

on owned(vmId, expectedName, ownerNote)
    tell application "UTM"
        set v to virtual machine id vmId
        if (name of v) is not expectedName then error "VM name does not match the demo record"
        set c to configuration of v
        if (notes of c) is not ownerNote then error "VM owner does not match the demo record"
        return v
    end tell
end owned

on run argv
    set action to item 1 of argv
    if action is "list" then
        tell application "UTM"
            set output to ""
            repeat with v in virtual machines
                set output to output & (id of v) & tab & (name of v) & tab & (my stateText(v)) & linefeed
            end repeat
            return output
        end tell
    else if action is "inspect" then
        tell application "UTM"
            set v to virtual machine id (item 2 of argv)
            return my row(v)
        end tell
    else if action is "clone" then
        set templateId to item 2 of argv
        set expectedName to item 3 of argv
        set ownerNote to item 4 of argv
        if expectedName does not start with "cw-demo-" then error "Invalid demo name"
        tell application "UTM"
            set sourceVM to virtual machine id templateId
            if name of sourceVM is not "cw-template" then error "Unexpected template name"
            if status of sourceVM is not stopped then error "Template must be stopped"
            repeat with v in virtual machines
                if name of v is expectedName then error "Demo name already exists; reconciliation is required"
            end repeat
            with timeout of 150 seconds
                duplicate sourceVM with properties {configuration:{name:expectedName, notes:ownerNote}}
            end timeout
            -- UTM 5.0.8 does not return the new object from duplicate.
            repeat with candidate in virtual machines
                if name of candidate is expectedName then
                    set checkedVM to my owned(id of candidate, expectedName, ownerNote)
                    return id of checkedVM
                end if
            end repeat
            error "Clone result is not yet visible; reconcile before retrying"
        end tell
    else if action is "find" then
        set expectedName to item 2 of argv
        set ownerNote to item 3 of argv
        tell application "UTM"
            repeat with v in virtual machines
                if name of v is expectedName then
                    set checkedVM to my owned(id of v, expectedName, ownerNote)
                    return id of checkedVM
                end if
            end repeat
        end tell
        return "ABSENT"
    else
        set v to my owned(item 2 of argv, item 3 of argv, item 4 of argv)
        tell application "UTM"
            if action is "start" then
                start v
                return my stateText(v)
            else if action is "network" then
                if status of v is not stopped then error "VM must be stopped before network setup"
                update configuration v with {network interfaces:{{index:0, mode:shared, address:(item 5 of argv)}}}
                return "CONFIGURED"
            else if action is "bootstrap" or action is "bootstrap-retry" then
                -- Release modifiers, then address only this owned VM's console.
                input scan code v codes {170, 182, 157, 184}
                if action is "bootstrap" then
                    input scan code v codes {56, 60, 188, 184}
                    delay 2
                    input scan code v codes {28, 156}
                    delay 1
                    input scan code v codes {19, 147, 24, 152, 24, 152, 20, 148, 28, 156}
                    delay 3
                else
                    -- Cancel an incomplete shell line without touching background agents.
                    input scan code v codes {29, 46, 174, 157, 28, 156}
                    delay 1
                end if
                set savedDelimiters to AppleScript's text item delimiters
                set AppleScript's text item delimiters to ","
                set eventItems to text items of (item 5 of argv)
                set AppleScript's text item delimiters to savedDelimiters
                set keyEvents to {}
                repeat with eventItem in eventItems
                    set end of keyEvents to (eventItem as integer)
                end repeat
                input scan code v codes keyEvents
                return "SENT"
            else if action is "inspect-owned" then
                return my row(v)
            else if action is "stop" then
                if status of v is not stopped then stop v by force
                return my stateText(v)
            else if action is "delete" then
                if status of v is not stopped then error "VM must be stopped before deletion"
                delete v
                return "DELETED"
            else
                error "Unknown operation"
            end if
        end tell
    end if
end run

import Foundation

struct UsageRow: Identifiable {
    let raw: Object
    let id: String
    let date: Date?
    let runningSince: Date?
    let tokens: Int?
    let cost: Double?
    let local: Bool
    let confirmedCall: Bool
    let inputTokens: Int?
    let cachedTokens: Int?
    let outputTokens: Int?
    static func newestFirst(_ a: UsageRow, _ b: UsageRow) -> Bool {
        let first = a.date ?? .distantPast, second = b.date ?? .distantPast
        return first == second ? a.id < b.id : first > second
    }
    init(raw: Object) {
        var raw = recordedCallTiming(raw)
        for key in ["prompt_preview","session_title"] {
            let text = raw.string(key)
            if text.contains("Files mentioned by the user:") || text.contains("## My request") || text.contains("<image") {
                raw[key] = requestPreview(text)
            }
        }
        self.raw = raw; id = raw.string("id"); date = parsedDate(raw["timestamp"]); runningSince = parsedDate(raw["duration_started_at"])
        tokens = Self.tokenCount(raw)
        if ["","priced","estimated"].contains(raw.string("pricing_status")), let value = raw.number("cost_usd"), value >= 0 { cost = value } else { cost = nil }
        local = raw.flag("local_origin") || raw.string("source_id").hasPrefix("local")
        let quality = String(raw.string("quality").split(separator:":").first ?? "")
        confirmedCall = ["","response","legacy_last"].contains(quality) || (quality == "cumulative_delta" && id.hasPrefix("response:"))
        inputTokens = raw.integer("input_tokens"); cachedTokens = raw.integer("cached_input_tokens"); outputTokens = raw.integer("output_tokens")
    }
    var pricingModelHint: String {
        let models = (raw["pricing_models"] as? [String] ?? [])+[raw.object("price_rates").string("model")]
        let names = Array(Set(models.filter {!$0.isEmpty})).sorted()
        return names.isEmpty ? "—":names.joined(separator:"\n")
    }
    var costText: String {
        let text = money(cost)
        return cost != nil && raw.string("client_kind") == "claude_code" && raw.string("pricing_status") == "estimated" ? "≈"+text : text
    }
    var title: String {
        if RequestClassification.isApproval(raw) { return L("自动审批审查", "Automatic approval review") }
        if raw.string("record_kind") == "context_compaction" { return L("上下文压缩", "Context compaction") }
        if raw.string("record_kind") == "user_request", !raw.string("prompt_preview").isEmpty { return raw.string("prompt_preview") }
        return raw.string("session_title").isEmpty ? raw.string("prompt_preview",raw.string("session_id")) : raw.string("session_title")
    }
    var modelLabel: String {
        let requested = raw.string("model"), observed = raw.string("upstream_model")
        return requestValueText(modelName(requested))+(observed.isEmpty ? "" : " → "+requestValueText(modelName(observed)))
    }
    private static func tokenCount(_ raw: Object) -> Int? {
        guard let total = raw.integer("total_tokens"), !raw.string("quality").hasPrefix("invalid") else { return nil }
        if raw["input_tokens"] != nil || raw["output_tokens"] != nil {
            guard let input = raw.integer("input_tokens"), let output = raw.integer("output_tokens"), total == input+output else { return nil }
        }
        return total
    }
    var duration: Double? {
        if raw.flag("duration_running"), let start = runningSince {
            let now = Date()
            if let refresh = raw.number("duration_refresh_at"), now.timeIntervalSince1970 >= refresh { return nil }
            return max(0,now.timeIntervalSince(start)) + (raw.number("duration_base_ms") ?? 0)/1000
        }
        return raw.number("duration_ms").map {$0/1000}
    }
    var outputTokensPerSecond: Double? {
        outputRate(over: duration)
    }
    var generationTokensPerSecond: Double? {
        outputRate(over: raw.number("streaming_duration_ms").map { $0 / 1000 })
    }
    private func outputRate(over seconds: Double?) -> Double? {
        guard raw.string("status") == "completed", !raw.flag("duration_running"),
              let seconds, seconds > 0, let outputTokens, outputTokens >= 0 else { return nil }
        let value = Double(outputTokens)/seconds
        return value.isFinite ? value : nil
    }
    var firstTokenSeconds: Double? { recordedTTFTMilliseconds(raw).map {$0/1000} }
}

// Interpret only timing attached to this metered call. A turn's duration and
// the timestamp of a complete assistant message are not call timing or TTFT.
func recordedCallTiming(_ input: Object) -> Object {
    var row=input
    guard !row.string("response_id").isEmpty || ["response:","modern:","legacy:"].contains(where:row.string("id").hasPrefix) else {return row}
    // Only explicit metadata on this call; item timestamps, message content,
    // thinkingDurationMs and the containing turn are not timing sources.
    for source in recordedTimingSources(row) where row.number("duration_ms").map({$0 >= 0}) != true {
        if let value=source.number("duration_ms"),value>=0 {row["duration_ms"]=value}
    }
    var milliseconds=row.number("duration_ms").flatMap {$0 >= 0 ? $0:nil}
    if milliseconds == nil {row.removeValue(forKey:"duration_ms")}
    let end=parsedDate(row["call_ended_at"])
    if milliseconds == nil,let start=parsedDate(row["call_started_at"]),let end,end>=start {milliseconds=end.timeIntervalSince(start)*1000;row["duration_ms"]=milliseconds;row["duration_source"]="call_bounds"}
    // Responses timestamps are Unix seconds belonging to this metered call.
    // They establish average response TPS, never first-token latency.
    if milliseconds == nil,row.string("client_kind") != "claude_code",
       ["","completed"].contains(row.string("status")),
       let start=row.number("created_at"),let end=row.number("completed_at"),
       start>=0,end>=start,end<253402300800 {
        milliseconds=(end-start)*1000
        row["duration_ms"]=milliseconds;row["duration_source"]="response_lifecycle"
        row["call_started_at"]=iso(Date(timeIntervalSince1970:start))
        row["call_ended_at"]=iso(Date(timeIntervalSince1970:end))
    }
    if milliseconds != nil,row.string("duration_source").isEmpty {row["duration_source"]="recorded_call"}
    if let ttft=recordedTTFTMilliseconds(row) {row["ttft_ms"]=ttft}
    else {row.removeValue(forKey:"ttft_ms")}
    if row.flag("call_duration_conflict") {row.removeValue(forKey:"duration_ms");milliseconds=nil}
    if row.flag("call_ttft_conflict") {row.removeValue(forKey:"ttft_ms")}
    let quality=String(row.string("quality").split(separator:":").first ?? "")
    let metered=["response","legacy_last"].contains(quality) || quality=="cumulative_delta" && row.string("id").hasPrefix("response:")
    let terminal=row.string("client_kind") != "claude_code" || row.flag("usage_terminal") || row.flag("terminal_usage")
    if metered,terminal,row.string("status").isEmpty,!row.flag("duration_running"),milliseconds != nil || end != nil {row["status"]="completed"}
    return row
}

private func recordedTimingSources(_ row: Object) -> [Object] {
    [row]+["timing","metrics"].compactMap {key in
        let source=row.object(key),response=source.string("response_id")
        return response.isEmpty || response == row.string("response_id") ? source:nil
    }
}

// Preserve explicit source timing only; a completed message is not a first token.
func recordedTTFTMilliseconds(_ raw: Object) -> Double? {
    guard !raw.flag("call_ttft_conflict") else {return nil}
    for source in recordedTimingSources(raw) {
        for key in ["ttft_ms","time_to_first_token_ms"] {
            if let value = source.number(key), value >= 0 { return value }
        }
        for key in ["ttft_seconds","time_to_first_token_seconds"] {
            if let value = source.number(key), value >= 0, (value*1000).isFinite { return value*1000 }
        }
    }
    return nil
}

private let recordedCallFields=["duration_ms","duration_source","call_started_at","call_ended_at","created_at","completed_at","ttft_ms","call_duration_conflict","call_ttft_conflict"]

// The transcript reader establishes response identity before calling this.
// A nested API response must match explicitly; never join calls by proximity.
func attachedCallTiming(_ source: Object,response: String,client: String = "codex") -> Object {
    guard !response.isEmpty,source.string("response_id").isEmpty || source.string("response_id") == response else {return [:]}
    var row: Object=[:]
    for key in recordedCallFields+["started_at","status","timing","metrics"] where source[key] != nil && !(source[key] is NSNull) {row[key]=source[key]}
    row["response_id"]=response;row["client_kind"]=client;row["quality"]="response"
    for (target,alias) in [("call_started_at","started_at"),("call_ended_at","completed_at")] where row[target] == nil {
        if let date=parsedDate(source[alias]),date.timeIntervalSince1970>=0,date.timeIntervalSince1970<253402300800 {row[target]=iso(date)}
    }
    row=recordedCallTiming(row)
    var result: Object=[:]
    for key in recordedCallFields where row[key] != nil && !(row[key] is NSNull) {result[key]=row[key]}
    let nested=source.object("response")
    if nested.string("id") == response {result=mergeRecordedCallTiming(result,attachedCallTiming(nested,response:response,client:client))}
    return result
}

// Timing and token fragments are independent facts. Missing fragments do not
// erase timing; conflicting explicit measurements remain unavailable.
func mergeRecordedCallTiming(_ old: Object,_ next: Object) -> Object {
    var result: Object=[:]
    for key in recordedCallFields {result[key]=(next[key] is NSNull ? nil:next[key]) ?? (old[key] is NSNull ? nil:old[key])}
    for (key,conflict) in [("duration_ms","call_duration_conflict"),("ttft_ms","call_ttft_conflict")] {
        if old.flag(conflict) || next.flag(conflict) || (old.number(key).flatMap {a in next.number(key).map {a != $0}} ?? false) {
            result[conflict]=true;result.removeValue(forKey:key)
        }
    }
    return result
}
func outputRateText(_ rate: Double?,unit: String = "TPS") -> String {
    guard let rate, rate.isFinite, rate >= 0 else { return "—" }
    return String(format:"%.0f",rate.rounded())+" "+unit
}

struct UsageSummary: Codable {
    var tokens: Int?
    var cost: Double?
    var calls = 0
    var requests = 0
    var input = 0
    var cached = 0
    var output = 0
    var unknownCosts = 0
    var incompleteRecords = 0
    var cacheRate: Double? { input > 0 ? Double(cached)/Double(input) : nil }
    var json: Object { ["tokens":tokens as Any? ?? NSNull(),"usd":cost as Any? ?? NSNull(),"user_requests":requests,"cache_hit_rate":cacheRate as Any? ?? NSNull(),"cost_complete":unknownCosts==0,"incomplete_records":incompleteRecords] }
    init(rows: [UsageRow] = [], requests: Int = 0) {
        self.requests = requests
        for row in rows {
            let cacheKnown=row.inputTokens.flatMap {input in row.cachedTokens.map {$0<=input}} ?? false
            if row.tokens == nil || row.cost == nil || !cacheKnown {incompleteRecords += 1}
            if let n = row.tokens { tokens = (tokens ?? 0)+n }
            if let n = row.cost { cost = (cost ?? 0)+n } else { unknownCosts += 1 }
            if row.confirmedCall { calls += 1 }
            if let i = row.inputTokens, let c = row.cachedTokens, c <= i { input += i; cached += c }
            output += row.outputTokens ?? 0
        }
    }
}

struct DayUsage: Codable, Identifiable, Equatable {
    var date: Date
    var tokens: Int?
    var cost: Double?
    var calls: Int
    var requests: Int = 0
    var id: Date { date }
}

struct ActivityStats {
    var total: Int?
    var peak: Int?
    var longestChat: Double?
    var durationPartial = false
    var currentStreak = 0
    var longestStreak = 0
    var fastPercent: Double?
    var effort = ""
    var effortPercent: Double?
    var unknownSpeed = 0
    var unknownEffort = 0
    var calls = 0
    var days: [DayUsage] = []
}

struct UsageSnapshot {
    var revision = UUID()
    var calls: [UsageRow] = []
    var requests: [UsageRow] = []
    var summaries: [String:UsageSummary] = [:]
    var activity = ActivityStats()
    var allDays: [DayUsage] = []
    var chatCandidates: [Object] = []
    var chatTitles: [String:String] = [:]
    var updated: Date?
    var callsByID: [String:UsageRow] = [:]
    var dailyUsage: [Date:UsageDay] = [:]
    var models: [String] = []
    var hasRunningTask = false
    func members(of row: UsageRow) -> [UsageRow] { (row.raw["member_ids"] as? [String] ?? []).compactMap {callsByID[$0]} }
    var widgetRequest: UsageRow?
}

enum Analytics {
    static func mergedSeconds(_ intervals: [(Date,Date)]) -> Double? {
        let sorted = intervals.filter {$0.1 >= $0.0}.sorted {$0.0 < $1.0}
        guard var current = sorted.first else { return nil }
        var total = 0.0
        for next in sorted.dropFirst() {
            if next.0 <= current.1 { current.1 = max(current.1,next.1) }
            else { total += current.1.timeIntervalSince(current.0); current = next }
        }
        return total + current.1.timeIntervalSince(current.0)
    }
    private static func interval(_ turn: Object) -> (Date,Date)? {
        guard ["completed","aborted"].contains(turn.string("status")), let end = parsedDate(turn["ended_at"]) else { return nil }
        if let start = parsedDate(turn["started_at"]), !turn.flag("started_inferred",true), end >= start { return (start,end) }
        if let ms = turn.number("duration_ms"), ms >= 0 { return (end.addingTimeInterval(-ms/1000),end) }
        return nil
    }
    static func build(records: [Object], turns inputTurns: [Object], links: [Object] = [], catalog: PricingCatalog, now: Date = Date(), preparedCalls: [UsageRow]? = nil, captureTurns: (([Object]) -> Void)? = nil) -> UsageSnapshot {
        var result = UsageSnapshot()
        var seenCalls = Set<String>()
        result.calls = (preparedCalls ?? records.map { UsageRow(raw:catalog.price($0)) }).filter { seenCalls.insert($0.id).inserted }.sorted(by:UsageRow.newestFirst)
        func reference(_ value: String,session: String) -> String { value.hasPrefix("turn:") ? value : "turn:"+session+":"+value }
        func callTurn(_ row: UsageRow) -> String {
            let requested = row.raw.string("request_turn_id")
            return requested.isEmpty ? row.raw.string("turn_id") : requested
        }
        let approvalOnlyTurns = Set(Dictionary(grouping:result.calls.filter {!$0.raw.string("session_id").isEmpty && !callTurn($0).isEmpty},by:{reference(callTurn($0),session:$0.raw.string("session_id"))})
            .filter {$0.value.allSatisfy {RequestClassification.isApproval($0.raw)}}.keys)
        let bySession = Dictionary(grouping:inputTurns,by:{$0.string("session_id")}).mapValues {$0.sorted {$0.string("started_at") < $1.string("started_at")}}
        let turns = inputTurns.map { original -> Object in
            var row = original
            let missingModel = ["","unknown"].contains(row.string("model").lowercased())
            if RequestClassification.isApproval(row) || (missingModel && approvalOnlyTurns.contains(row.string("id"))) {
                row["record_kind"] = RequestClassification.approval; row["is_approval_review"] = true
            }
            if row.flag("is_subagent"), !RequestClassification.isApproval(row) {
                let start = row.string("started_at"), session = row.string("session_id"), turn = row.string("turn_id")
                let applicable = links.filter { link in
                    let child = link.string("child_session_id")
                    let matches = !child.isEmpty ? child == session : (!row.string("parent_session_id").isEmpty && link.string("parent_session_id") == row.string("parent_session_id") && !row.string("agent_path").isEmpty && link.string("target") == row.string("agent_path"))
                    guard matches else { return false }
                    if !link.string("child_turn_id").isEmpty { return link.string("child_turn_id") == turn }
                    // A spawn names the child's first turn. started_at may be
                    // rounded to seconds while the spawn retains milliseconds.
                    if link.string("kind") == "spawn" {
                        guard let spawned = parsedDate(link["timestamp"]), let started = parsedDate(start), floor(spawned.timeIntervalSince1970) <= floor(started.timeIntervalSince1970) else { return false }
                        return bySession[session]?.first?.string("turn_id") == turn
                    }
                    guard link.string("timestamp") <= start else { return false }
                    return bySession[session]?.first(where:{$0.string("started_at") >= link.string("timestamp")})?.string("turn_id") == turn
                }.sorted {$0.string("timestamp") > $1.string("timestamp")}
                let parents = Set(applicable.map {reference($0.string("parent_turn_id"),session:$0.string("parent_session_id"))})
                if parents.count == 1, let link = applicable.first {
                    row["parent_session_id"] = link["parent_session_id"]; row["parent_turn_id"] = link["parent_turn_id"]
                } else if parents.count > 1 || bySession[session]?.first?.string("turn_id") != turn { row["parent_turn_id"] = nil
                }
            }
            return row
        }
        var turnMap = Dictionary(turns.map { ($0.string("id"),$0) },uniquingKeysWith: { old,new in
            old.merging(new.filter { !($0.value is NSNull) && !($0.value is String && ($0.value as? String) == "") },uniquingKeysWith: { _,new in new })
        })
        for call in result.calls {
            let session = call.raw.string("session_id"), turn = callTurn(call)
            guard !session.isEmpty, !turn.isEmpty else { continue }
            let id = reference(turn,session:session)
            if turnMap[id] == nil {
                var inferred: Object = ["id":id,"session_id":session,"turn_id":turn,"started_inferred":true,"verified":true]
                if approvalOnlyTurns.contains(id) {
                    inferred["record_kind"] = RequestClassification.approval; inferred["is_approval_review"] = true
                    for key in ["model","parent_session_id","parent_turn_id"] { inferred[key] = call.raw[key] }
                }
                turnMap[id] = inferred
            }
        }
        let approvalTurns = Set(turnMap.filter {RequestClassification.isApproval($0.value)}.keys)
        let sessionParents = Dictionary(grouping:inputTurns.filter {$0.flag("is_subagent") && !$0.string("parent_session_id").isEmpty},by:{$0.string("session_id")})
            .mapValues {Set($0.map {$0.string("parent_session_id")})}
        func scopedRoot(_ row: Object) -> String {
            let value = row.string("root_turn_id"), session = row.string("session_id")
            guard !value.isEmpty, value != row.string("turn_id") else { return "" }
            let local = reference(value,session:session)
            if turnMap[local]?.string("session_id") == session { return local }
            guard row.flag("is_subagent") else { return "" }
            // Modern child contexts carry the root turn in an ancestor thread,
            // not in their own thread. Resolve only through recorded parent IDs.
            var pending = Array(sessionParents[session] ?? []), visited: Set<String> = [session], candidates = Set<String>()
            while !pending.isEmpty, visited.count <= 64 {
                let parent = pending.removeLast()
                guard visited.insert(parent).inserted else { continue }
                let key = reference(value,session:parent)
                if turnMap[key]?.string("session_id") == parent { candidates.insert(key) }
                pending += (sessionParents[parent] ?? []).filter {!visited.contains($0)}
            }
            return candidates.count == 1 ? candidates.first! : ""
        }
        var rootCache: [String:String] = [:]
        func root(_ id: String) -> String {
            if let known = rootCache[id] { return known }
            var cursor = id, seen = Set<String>()
            for _ in 0..<64 {
                guard seen.insert(cursor).inserted, let row = turnMap[cursor] else { break }
                var parent = ""
                if !row.string("alias_of").isEmpty { parent = reference(row.string("alias_of"),session:row.string("session_id")) }
                else if !RequestResume.ownsMainMessage(row) {
                    if !row.string("continuation_of").isEmpty { parent = reference(row.string("continuation_of"),session:row.string("session_id")) }
                    else { parent = scopedRoot(row) }
                }
                if parent.isEmpty, row.flag("is_subagent") || RequestClassification.isApproval(row), !row.string("parent_session_id").isEmpty, !row.string("parent_turn_id").isEmpty { parent = reference(row.string("parent_turn_id"),session:row.string("parent_session_id")) }
                if parent.isEmpty || turnMap[parent] == nil { break }
                cursor = parent
            }
            for key in seen { rootCache[key] = cursor }
            return cursor
        }
        var grouped: [String:[UsageRow]] = [:], groupTurns: [String:[Object]] = [:]
        for row in turns where row.flag("verified",true) && row.string("alias_of").isEmpty { groupTurns[root(row.string("id")),default:[]].append(row) }
        for row in result.calls {
            let turn = callTurn(row), session = row.raw.string("session_id")
            guard !session.isEmpty, !turn.isEmpty else {
                var raw = row.raw
                raw["record_kind"] = RequestClassification.isApproval(raw) ? RequestClassification.approval : "unassigned"
                if RequestClassification.isApproval(raw) { raw["prompt_preview"] = L("自动审批审查", "Automatic approval review") }
                result.requests.append(UsageRow(raw:raw)); continue
            }
            grouped[root(reference(turn,session:session)),default:[]].append(row)
        }
        for id in Set(grouped.keys).union(groupTurns.keys) {
            let calls = grouped[id] ?? [], members = groupTurns[id] ?? []
            guard let own = turnMap[id] else { continue }
            guard !calls.isEmpty || !own.string("prompt_preview").isEmpty || members.contains(where: { !$0.string("prompt_preview").isEmpty }) else { continue }
            var row = own
            let approval = RequestClassification.isApproval(own)
            let displayMembers = members.filter {!RequestClassification.isApproval($0)}
            let displayCalls = approval ? calls : calls.filter {!RequestClassification.isApproval($0.raw) && !approvalTurns.contains(reference(callTurn($0),session:$0.raw.string("session_id")))}
            let prompt = ([own]+displayMembers).map { requestPreview($0.string("prompt_preview")) }.first { !$0.isEmpty }
                ?? displayCalls.map { $0.raw.string("prompt_preview") }.first { !$0.isEmpty }
            let maintenance = own.string("record_kind") == "context_compaction"
            row["prompt_preview"] = approval ? L("自动审批审查", "Automatic approval review") : maintenance ? L("上下文压缩", "Context compaction") : prompt ?? "—"
            let summary = UsageSummary(rows:calls)
            row["id"] = id; row["record_kind"] = approval ? RequestClassification.approval : maintenance ? "context_compaction" : "user_request"
            let ownCalls = calls.filter {$0.raw.string("session_id") == own.string("session_id")}
            if row.string("cwd").isEmpty { row["cwd"] = ownCalls.first(where:{!$0.raw.string("cwd").isEmpty})?.raw["cwd"] }
            if row.string("session_cwd").isEmpty { row["session_cwd"] = ownCalls.first(where:{!$0.raw.string("session_cwd").isEmpty})?.raw["session_cwd"] }
            let messageMembers = members.filter {!$0.flag("is_subagent") && (approval || !RequestClassification.isApproval($0))}.sorted {$0.string("id") < $1.string("id")}
            if messageMembers.contains(where:{!$0.string("message_digest").isEmpty}) {
                row["message_digest"] = identity(messageMembers.map {[$0.string("id"),$0.string("message_digest")]})
                row["message_revision"] = messageMembers.reduce(0) {$0+($1.integer("message_revision") ?? 0)}
            }
            row["timestamp"] = own["started_at"] ?? calls.last?.raw["timestamp"]
            row["total_tokens"] = summary.tokens; row["cost_usd"] = summary.cost; row["pricing_status"] = summary.unknownCosts > 0 ? "estimated" : "priced"
            row["pricing_models"] = Array(Set(calls.map {$0.raw.object("price_rates").string("model")}.filter {!$0.isEmpty})).sorted()
            row["call_count"] = summary.calls; row["cache_hit_rate"] = summary.cacheRate
            let ownSources = (own["source_ids"] as? [String] ?? [])+[own.string("source_id")]
            row["local_origin"] = calls.contains(where:{$0.local}) || ownSources.contains {$0 == "local" || $0.hasPrefix("local:")}
            row["is_subagent"] = own.flag("is_subagent")
            row["member_ids"] = calls.map(\.id)
            row["member_turn_keys"] = members.map {$0.string("id")}
            row["resume_turn_ids"] = members.filter {!$0.string("continuation_of").isEmpty}.map {$0.string("turn_id")}
            for key in ["input_tokens","cached_input_tokens","cache_write_input_tokens","output_tokens","reasoning_output_tokens"] { row[key] = calls.reduce(0) {$0+($1.raw.integer(key) ?? 0)} }
            let models = Array(Set(displayCalls.map {$0.raw.string("model")}.filter {!$0.isEmpty})).sorted()
            row["model"] = own.string("model").isEmpty ? (models.count == 1 ? models[0] : models.joined(separator:" + ")):own.string("model")
            if row.string("model_display_name").isEmpty,let first = ownCalls.first {RequestModelNames.copy(first.raw,to:&row)}
            for key in ["reasoning_effort","service_tier"] {
                // The main request owns its captured effort; child calls keep
                // their individual settings in the member details.
                if key == "reasoning_effort", requestValueText(own.string(key)) != "—" { continue }
                let values = Set(displayCalls.map {$0.raw.string(key)}.filter {!$0.isEmpty})
                row[key] = values.count == 1 ? values.first : values.isEmpty ? own[key] : nil
            }
            row["model_context_window"] = displayCalls.compactMap {$0.raw.integer("model_context_window")}.max() ?? own.integer("model_context_window")
            let upstreams = Set(displayCalls.map {$0.raw.string("upstream_model")}.filter {!$0.isEmpty})
            if !upstreams.isEmpty { row["upstream_model"] = upstreams.sorted().joined(separator:" + ") }
            row["upstream_mismatched"] = displayCalls.contains { !$0.raw.string("upstream_model").isEmpty && !$0.raw.string("model").isEmpty && $0.raw.string("upstream_model") != $0.raw.string("model") }
            row["session_title"] = calls.first?.raw["session_title"]
            row["output_preview"] = (approval ? members : displayMembers).sorted {$0.string("observed_at") > $1.string("observed_at")}.first(where:{!$0.string("output_preview").isEmpty})? ["output_preview"]
            let statusMembers = approval ? members : displayMembers
            let intervals = statusMembers.compactMap(interval)
            let completed = !statusMembers.isEmpty && statusMembers.allSatisfy {["completed","aborted"].contains($0.string("status"))}
            let running = statusMembers.filter {$0.string("status") == "running" && (parsedDate($0["observed_at"]).map {now.timeIntervalSince($0) < 900} ?? false)}
            if !running.isEmpty, let start = running.compactMap({parsedDate($0["started_at"])}).min() {
                row["status"] = "running"; row["duration_running"] = true; row["duration_started_at"] = iso(start)
                row["duration_base_ms"] = mergedSeconds(intervals.filter {$0.1 <= start}).map {$0*1000}
            } else if completed && intervals.count == statusMembers.count {
                row["duration_running"] = false; row["duration_ms"] = mergedSeconds(intervals).map {$0*1000}
                let latestContinuation = statusMembers.filter {!$0.string("continuation_of").isEmpty && !$0.flag("is_subagent")}
                    .max { $0.string("ended_at",$0.string("started_at")) < $1.string("ended_at",$1.string("started_at")) }
                row["status"] = latestContinuation?.string("status") ?? own.string("status")
            } else { row["duration_running"] = false; row["duration_ms"] = nil; row["status"] = "unknown" }
            if row.string("status") == "completed", let end = statusMembers.compactMap({ parsedDate($0["ended_at"]) }).max() {
                row["completed_at"] = end.timeIntervalSince1970
            } else { row["completed_at"] = nil }
            result.requests.append(UsageRow(raw:row))
        }
        result.requests.sort(by:UsageRow.newestFirst)
        captureTurns?(turns)
        return finish(result,turns:turns,now:now)
    }

    // Shared by full builds and scoped updates. Scoped callers supply only the
    // day buckets they have refreshed and keep the rest of the committed set.
    static func finish(_ snapshot: UsageSnapshot, turns: [Object], now: Date, dailyUsage: [Date:UsageDay]? = nil) -> UsageSnapshot {
        var result = snapshot
        let mainRequests = result.requests.filter {UsageDay.isRequest($0)}
        result.widgetRequest = mainRequests.first(where:{$0.raw.string("status") == "running"}) ?? mainRequests.filter { $0.raw.string("status") == "completed" }.max { ($0.raw.number("completed_at") ?? $0.date?.timeIntervalSince1970 ?? 0) < ($1.raw.number("completed_at") ?? $1.date?.timeIntervalSince1970 ?? 0) }
        let calendar = Calendar.current, startToday = calendar.startOfDay(for:now)
        let periods: [(String,Date)] = [("today",startToday),("week",calendar.date(byAdding:.day,value:-6,to:startToday)!),("month",calendar.date(byAdding:.day,value:-29,to:startToday)!),("all",.distantPast)]
        let local = result.calls.filter {$0.local && ($0.date ?? .distantFuture) <= now}
        if let dailyUsage {
            result.dailyUsage = dailyUsage
            let days = dailyUsage.keys.sorted(by:>)
            for (key,start) in periods {
                var total = UsageSummary()
                for day in days.prefix(while: { $0 >= start }) {
                    if let usage = dailyUsage[day] { total.merge(usage.summary) }
                }
                result.summaries[key] = total
            }
        } else {
            for (key,start) in periods {
                result.summaries[key] = UsageSummary(rows:local.filter {($0.date ?? .distantPast) >= start},requests:mainRequests.filter {($0.date ?? .distantPast) >= start && ($0.date ?? .distantFuture) <= now}.count)
            }
            var byDay: [Date:[UsageRow]] = [:]
            for row in local {
                if let date = row.date { byDay[calendar.startOfDay(for:date),default:[]].append(row) }
            }
            let requestsByDay = Dictionary(grouping:mainRequests.filter {($0.date ?? .distantFuture) <= now},by:{calendar.startOfDay(for:$0.date!)}).mapValues(\.count)
            for day in Set(byDay.keys).union(requestsByDay.keys) {
                result.dailyUsage[day] = UsageDay(rows:byDay[day] ?? [],requests:requestsByDay[day] ?? 0)
            }
        }
        result.allDays = result.dailyUsage.map { $0.value.bucket(on:$0.key) }.sorted { $0.date < $1.date }
        result.activity.total = result.summaries["all"]?.tokens
        result.activity.peak = result.allDays.compactMap(\.tokens).max()
        let localPairs = Set(local.map {$0.raw.string("session_id")+":"+$0.raw.string("turn_id")})
        result.hasRunningTask = turns.contains { turn in
            guard !RequestClassification.isApproval(turn), turn.string("status") == "running", turn.flag("verified",true),
                  let stamp = parsedDate(turn["observed_at"]), stamp <= now, now.timeIntervalSince(stamp) < 900 else { return false }
            let sources = (turn["source_ids"] as? [String] ?? [])+[turn.string("source_id")]
            return sources.contains {$0 == "local" || $0.hasPrefix("local:")} || localPairs.contains(turn.string("session_id")+":"+turn.string("turn_id"))
        }
        let threadParents = Dictionary(turns.filter {$0.flag("is_subagent") && !$0.string("parent_session_id").isEmpty}.map {($0.string("session_id"),$0.string("parent_session_id"))},uniquingKeysWith:{$1})
        var localIntervals: [String:[(Date,Date)]] = [:]
        for turn in turns where localPairs.contains(turn.string("session_id")+":"+turn.string("turn_id")) {
            var thread = turn.string("session_id"), seen = Set<String>()
            while seen.insert(thread).inserted, let parent = threadParents[thread] { thread = parent }
            if let range = interval(turn), range.1 <= now { localIntervals[thread,default:[]].append(range) }
            else { result.activity.durationPartial = true }
        }
        result.activity.longestChat = localIntervals.values.compactMap(mergedSeconds).max()
        let activeDays = Set(result.allDays.filter {$0.calls > 0}.map(\.date))
        var run = 0, last: Date?
        for day in activeDays.sorted() {
            run = last.flatMap {calendar.date(byAdding:.day,value:1,to:$0)} == day ? run+1 : 1
            result.activity.longestStreak = max(result.activity.longestStreak,run); last = day
        }
        var cursor = activeDays.contains(startToday) ? startToday : calendar.date(byAdding:.day,value:-1,to:startToday)!
        while activeDays.contains(cursor) { result.activity.currentStreak += 1; cursor = calendar.date(byAdding:.day,value:-1,to:cursor)! }
        let knownCalls = local.filter(\.confirmedCall)
        result.activity.calls = knownCalls.count
        if !knownCalls.isEmpty {
            result.activity.fastPercent = Double(knownCalls.filter {normalizedTier($0.raw.string("service_tier")) == "priority"}.count)/Double(knownCalls.count)*100
            result.activity.unknownSpeed = knownCalls.filter {normalizedTier($0.raw.string("service_tier")) == "unknown"}.count
            var efforts: [String:Int] = [:]
            for row in knownCalls { efforts[row.raw.string("reasoning_effort"),default:0] += 1 }
            result.activity.unknownEffort = efforts.removeValue(forKey:"") ?? 0
            if let most = efforts.max(by:{$0.value < $1.value}) { result.activity.effort = most.key; result.activity.effortPercent = Double(most.value)/Double(knownCalls.count)*100 }
        }
        let byDay = Dictionary(result.allDays.map {($0.date,$0)},uniquingKeysWith:{$1})
        result.activity.days = (-364...0).map { offset in let date = calendar.date(byAdding:.day,value:offset,to:startToday)!; return byDay[date] ?? DayUsage(date:date,tokens:0,cost:0,calls:0) }
        var parents: [String:String] = [:], created: [String:Date] = [:], seen = Set<String>()
        let localThreads = Set(local.map {$0.raw.string("session_id")})
        for turn in turns where localThreads.contains(turn.string("session_id")) {
            let id = turn.string("session_id"); guard !id.isEmpty else { continue }; seen.insert(id)
            if turn.flag("is_subagent"), !turn.string("parent_session_id").isEmpty { parents[id] = turn.string("parent_session_id") }
            if let start = parsedDate(turn["started_at"]) { created[id] = min(created[id] ?? start,start) }
        }
        for row in local {
            let id = row.raw.string("session_id"); guard !id.isEmpty else { continue }; seen.insert(id)
            if !row.title.isEmpty { result.chatTitles[id] = row.title }
        }
        func rootThread(_ id: String) -> String {
            var current = id, visited = Set<String>()
            while visited.insert(current).inserted, let parent = parents[current], seen.contains(parent) { current = parent }
            return current
        }
        var descendants: [String:[String]] = [:]
        for id in seen { let parent = rootThread(id); if parent != id { descendants[parent,default:[]].append(id) } }
        result.chatCandidates = seen.filter {rootThread($0) == $0}.sorted { (created[$0] ?? .distantPast) > (created[$1] ?? .distantPast) }.map { id in
            ["thread_id":id,"created_at":created[id].map(iso) as Any? ?? NSNull(),"descendant_thread_ids":descendants[id] ?? []]
        }
        result.callsByID = Dictionary(result.calls.map {($0.id,$0)},uniquingKeysWith:{$1})
        result.models = Set((result.calls+result.requests).map {$0.raw.string("model")}.filter {!$0.isEmpty}).sorted()
        result.updated = now
        return result
    }
}

struct UsageRange {
    let start: Date
    let end: Date
    init(period: String,from: Date = Date(),through: Date = Date(),now: Date = Date()) {
        let calendar = Calendar.current, today = calendar.startOfDay(for:now)
        switch period {
        case "all": start = .distantPast
        case "custom": start = calendar.startOfDay(for:min(from,through))
        default: start = calendar.date(byAdding:.day,value:period == "today" ? 0 : period == "week" ? -6 : -29,to:today)!
        }
        end = period == "custom" ? min(now,calendar.date(byAdding:.day,value:1,to:calendar.startOfDay(for:max(from,through)))!) : now
    }
    func contains(_ row: UsageRow) -> Bool { row.date.map {$0 >= start && $0 <= end} ?? false }
    func buckets(_ rows: [UsageRow],requests: [UsageRow] = [],granularity: String) -> [DayUsage] {
        var calendar = Calendar.current; calendar.firstWeekday = 2
        let component: Calendar.Component = granularity == "hour" ? .hour : granularity == "week" ? .weekOfYear : .day
        let begin = start == .distantPast ? (rows+requests).compactMap(\.date).min() ?? calendar.startOfDay(for:end) : start
        var groups: [Date:[UsageRow]] = [:]
        for row in rows { if let date = row.date, let lower = calendar.dateInterval(of:component,for:date)?.start { groups[lower,default:[]].append(row) } }
        let requestCounts = Dictionary(grouping:requests,by:{calendar.dateInterval(of:component,for:$0.date!)!.start}).mapValues(\.count)
        var cursor = calendar.dateInterval(of:component,for:begin)!.start, result: [DayUsage] = []
        while cursor <= end {
            let entries = groups[cursor] ?? [], total = UsageSummary(rows:entries)
            result.append(DayUsage(date:cursor,tokens:entries.isEmpty ? 0 : total.tokens,cost:entries.isEmpty ? 0 : total.cost,calls:total.calls,requests:requestCounts[cursor] ?? 0))
            guard let next = calendar.date(byAdding:component,value:1,to:cursor), next > cursor else { break }; cursor = next
        }
        return result
    }
}

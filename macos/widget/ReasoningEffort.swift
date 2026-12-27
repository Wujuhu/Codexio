import Foundation

// Both the app and the widget compile this file, including for older snapshots.
func logEffortName(_ value: String) -> String {
    let label = value.trimmingCharacters(in: .whitespacesAndNewlines)
    switch label.lowercased() {
    case "none", "无": return "None"
    case "minimal", "最轻": return "Minimal"
    case "instant": return "Instant"
    case "light": return "Light"
    case "low", "轻度": return "Low"
    case "medium", "中等": return "Medium"
    case "high", "高度": return "High"
    case "xhigh", "extra high", "extra_high", "extra-high", "极高": return "Extra High"
    case "max", "最高": return "Max"
    case "ultra", "超高": return "Ultra"
    case "pro": return "Pro"
    case "persistent", "持久", "持久模式", "持续", "持续模式": return "Persistent"
    case "mixed", "混合": return "Mixed"
    case "", "unknown", "未知", "auto", "-", "–", "—": return "—"
    default: return label
    }
}

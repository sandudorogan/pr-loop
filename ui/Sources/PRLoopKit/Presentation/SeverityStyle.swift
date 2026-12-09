public struct SeverityStyle: Hashable, Sendable {
    public enum Weight: Hashable, Sendable { case pill, icon, faint }

    public let symbol: String
    public let tone: Tone
    public let label: String
    public let weight: Weight

    public init(_ severity: Severity) {
        (symbol, tone, weight) =
            switch severity {
            case .critical: ("exclamationmark.octagon.fill", .bad, .pill)
            case .high: ("exclamationmark.triangle.fill", .attention, .pill)
            case .medium: ("exclamationmark.circle.fill", .caution, .icon)
            case .low: ("info.circle", .neutral, .faint)
            case .unknown: ("questionmark.circle", .neutral, .faint)
            }
        label = severity.rawValue
    }
}

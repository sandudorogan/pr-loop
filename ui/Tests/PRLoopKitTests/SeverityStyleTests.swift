import Foundation
import PRLoopKit
import Testing

@Suite struct SeverityStyleTests {
    @Test(
        "maps every severity to a symbol, a tone, its word and its weight",
        arguments: [
            (Severity.critical, "exclamationmark.octagon.fill", Tone.bad, "critical", SeverityStyle.Weight.pill),
            (.high, "exclamationmark.triangle.fill", .attention, "high", .pill),
            (.medium, "exclamationmark.circle.fill", .caution, "medium", .icon),
            (.low, "info.circle", .neutral, "low", .faint),
            (.unknown("blocker"), "questionmark.circle", .neutral, "blocker", .faint),
        ])
    func style(severity: Severity, symbol: String, tone: Tone, label: String, weight: SeverityStyle.Weight) {
        let style = SeverityStyle(severity)
        #expect((style.symbol, style.tone, style.label, style.weight) == (symbol, tone, label, weight))
    }

    @Test("lists only the severities that have findings, worst first")
    func nonZero() throws {
        let json = #"{"critical": 1, "high": 0, "medium": 2, "low": 3}"#
        let counts = try JSONDecoder().decode(SeverityCounts.self, from: Data(json.utf8))
        #expect(counts.nonZero.map { "\($0.count) \($0.severity.rawValue)" } == ["1 critical", "2 medium", "3 low"])
    }
}

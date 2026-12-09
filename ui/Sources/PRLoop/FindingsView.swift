import PRLoopKit
import SwiftUI

struct FindingsView: View {
    let findings: Findings

    var body: some View {
        VStack(alignment: .leading, spacing: 8) {
            Text(findings.header).font(.subheadline.weight(.semibold))
            if let note = findings.staleNote {
                Label(note, systemImage: "clock.arrow.circlepath").foregroundStyle(Tone.attention.color)
                if let at = findings.reviewedAt {
                    Text("Last reviewed \(at, format: .relative(presentation: .named))")
                        .font(.caption).foregroundStyle(.secondary)
                }
            }
            if !findings.top.isEmpty {
                ForEach(findings.top, id: \.self) { TopFindingRow(finding: $0) }
                Divider()
            }
            ForEach(findings.reviewers) { ReviewerRow(reviewer: $0) }
        }
    }
}

private struct ReviewerRow: View {
    let reviewer: ReviewerFindings

    var body: some View {
        OptionalLink(url: reviewer.url) {
            HStack(alignment: .firstTextBaseline) {
                VStack(alignment: .leading, spacing: 2) {
                    Text(reviewer.label).lineLimit(1)
                    Text(verbatim: "\(reviewer.result.label) · \(reviewer.atFloor) at floor")
                        .font(.caption).foregroundStyle(.secondary)
                }
                Spacer()
                ForEach(reviewer.counts.nonZero, id: \.severity) {
                    SeverityMark(severity: $0.severity, count: $0.count)
                }
            }
        }
        .help("Ran on \(reviewer.engine)")
    }
}

private struct TopFindingRow: View {
    let finding: TopFinding

    var body: some View {
        OptionalLink(url: finding.url) {
            VStack(alignment: .leading, spacing: 2) {
                HStack(alignment: .firstTextBaseline) {
                    SeverityMark(severity: finding.severity)
                    Text(finding.title).lineLimit(1).truncationMode(.tail)
                }
                Text([finding.location, finding.reviewer].compactMap(\.self).joined(separator: " · "))
                    .font(.caption).foregroundStyle(.secondary).lineLimit(1).truncationMode(.middle)
            }
        }
    }
}

private struct SeverityMark: View {
    let severity: Severity
    var count: Int?

    var body: some View {
        let style = SeverityStyle(severity)
        let word = count.map { "\($0) \(style.label)" } ?? style.label
        Group {
            switch style.weight {
            case .pill:
                Label {
                    Text(word)
                } icon: {
                    Image(systemName: style.symbol).foregroundStyle(style.tone.color)
                }
                .font(.caption)
                .padding(.horizontal, 6)
                .padding(.vertical, 1)
                .background(.quaternary, in: .capsule)
            case .icon:
                icon(style.symbol, count).font(.callout).foregroundStyle(style.tone.color)
            case .faint:
                icon(style.symbol, count).font(.caption).foregroundStyle(.tertiary)
            }
        }
        .help(word)
        .accessibilityElement(children: .ignore)
        .accessibilityLabel(word)
    }

    private func icon(_ symbol: String, _ count: Int?) -> some View {
        HStack(spacing: 2) {
            Image(systemName: symbol)
            if let count { Text(verbatim: "\(count)").monospacedDigit() }
        }
    }
}

private struct OptionalLink<Content: View>: View {
    let url: URL?
    @ViewBuilder let content: Content
    @Environment(\.openURL) private var openURL

    var body: some View {
        if let url {
            Button {
                openURL(url)
            } label: {
                content.contentShape(.rect)
            }
            .buttonStyle(.plain)
        } else {
            content
        }
    }
}

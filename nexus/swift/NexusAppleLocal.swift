import Foundation
import FoundationModels

@main
struct NexusAppleLocal {
    static let maxInputBytes = 12_000
    static let maxOutputBytes = 8_192

    static func main() async {
        let arguments = CommandLine.arguments.dropFirst()
        guard arguments.count == 1, let mode = arguments.first,
              mode == "probe" || mode == "respond" else { exit(64) }
        guard #available(macOS 26.0, *) else { exit(69) }
        await run(mode)
    }

    @available(macOS 26.0, *)
    static func run(_ mode: String) async {
        let model = SystemLanguageModel.default
        switch model.availability {
        case .available: break
        case .unavailable(.deviceNotEligible): exit(70)
        case .unavailable(.appleIntelligenceNotEnabled): exit(71)
        case .unavailable(.modelNotReady): exit(72)
        default: exit(69)
        }
        if mode == "probe" { return }

        do {
            let input = FileHandle.standardInput
            var bytes = Data()
            while bytes.count <= maxInputBytes {
                guard let chunk = try input.read(upToCount: maxInputBytes + 1 - bytes.count),
                      !chunk.isEmpty else { break }
                bytes.append(chunk)
            }
            guard !bytes.isEmpty, bytes.count <= maxInputBytes,
                  let prompt = String(data: bytes, encoding: .utf8) else { exit(65) }

            let session = LanguageModelSession(model: model, tools: [], instructions: nil as Instructions?)
            let response = try await session.respond(
                to: prompt,
                options: GenerationOptions(maximumResponseTokens: 256)
            )
            let output = Data(response.content.utf8)
            guard output.count <= maxOutputBytes,
                  !response.content.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty else { exit(66) }
            try FileHandle.standardOutput.write(contentsOf: output)
        } catch {
            // Framework errors can contain prompt details. Export only a fixed status.
            exit(67)
        }
    }
}

import AppKit
import ImageIO
import PDFKit
import Vision

// Reads one local attachment, writes only recognised text to the caller.
func recognise(_ image: CGImage) throws -> String {
    let request = VNRecognizeTextRequest()
    request.recognitionLevel = .accurate
    let supported = try request.supportedRecognitionLanguages()
    let languages = ["ru-RU", "en-US"].filter { supported.contains($0) }
    if !languages.isEmpty { request.recognitionLanguages = languages }
    request.usesLanguageCorrection = true
    try VNImageRequestHandler(cgImage: image, options: [:]).perform([request])
    return (request.results ?? []).compactMap { $0.topCandidates(1).first?.string }.joined(separator: "\n")
}

func readTicket(_ url: URL) throws -> String {
    if let document = PDFDocument(url: url), document.pageCount > 0 {
        var pages: [String] = []
        for n in 0..<min(document.pageCount, 6) {
            guard let page = document.page(at: n) else { continue }
            let text = page.string ?? ""
            if text.filter({$0.isLetter || $0.isNumber}).count >= 40 {
                pages.append(text)
            } else {
                let size = page.bounds(for: .mediaBox).size
                let scale = 2000 / max(1, max(size.width, size.height))
                let thumbnail = page.thumbnail(of: CGSize(width: size.width * scale, height: size.height * scale), for: .mediaBox)
                if let image = thumbnail.cgImage(forProposedRect: nil, context: nil, hints: nil) {
                    pages.append(try recognise(image))
                }
            }
        }
        return pages.joined(separator: "\n\n")
    }
    guard let source = CGImageSourceCreateWithURL(url as CFURL, nil) else { return "" }
    let options: [CFString: Any] = [kCGImageSourceCreateThumbnailFromImageAlways: true,
        kCGImageSourceCreateThumbnailWithTransform: true, kCGImageSourceThumbnailMaxPixelSize: 2400]
    guard let image = CGImageSourceCreateThumbnailAtIndex(source, 0, options as CFDictionary) else { return "" }
    return try recognise(image)
}

if CommandLine.arguments.count == 2 {
    do { print(String((try readTicket(URL(fileURLWithPath: CommandLine.arguments[1]))).prefix(18000))) }
    catch { exit(1) }
}

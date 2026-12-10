import AVFoundation
import AppKit

// Usage: swift frames.swift <video> <outDir> sheet|thumbs <args>
let args = CommandLine.arguments
let src = URL(fileURLWithPath: args[1])
let outDir = args[2]
let mode = args[3]
let asset = AVURLAsset(url: src)
let gen = AVAssetImageGenerator(asset: asset)
gen.appliesPreferredTrackTransform = true
gen.requestedTimeToleranceBefore = CMTime(seconds: 0.2, preferredTimescale: 600)
gen.requestedTimeToleranceAfter = CMTime(seconds: 0.2, preferredTimescale: 600)

func frame(_ t: Double, width: CGFloat) -> CGImage? {
    gen.maximumSize = CGSize(width: width, height: width)
    return try? gen.copyCGImage(at: CMTime(seconds: t, preferredTimescale: 600), actualTime: nil)
}

func writeJPEG(_ image: NSImage, _ path: String, quality: Double) {
    guard let tiff = image.tiffRepresentation, let rep = NSBitmapImageRep(data: tiff),
          let data = rep.representation(using: .jpeg, properties: [.compressionFactor: quality]) else { return }
    try? data.write(to: URL(fileURLWithPath: path))
}

if mode == "sheet" {
    // contact sheet: start, end, step, columns
    let start = Double(args[4])!, end = Double(args[5])!, step = Double(args[6])!
    let cols = 4, cellW: CGFloat = 360, cellH: CGFloat = 250
    var times: [Double] = []
    var t = start
    while t <= end { times.append(t); t += step }
    let rows = Int(ceil(Double(times.count) / Double(cols)))
    let sheet = NSImage(size: NSSize(width: CGFloat(cols) * cellW, height: CGFloat(rows) * cellH))
    sheet.lockFocus()
    NSColor.white.setFill()
    NSRect(x: 0, y: 0, width: sheet.size.width, height: sheet.size.height).fill()
    for (i, time) in times.enumerated() {
        let col = i % cols, row = i / cols
        let x = CGFloat(col) * cellW, y = sheet.size.height - CGFloat(row + 1) * cellH
        if let cg = frame(time, width: cellW) {
            let img = NSImage(cgImage: cg, size: NSSize(width: cg.width, height: cg.height))
            let h = cellW * CGFloat(cg.height) / CGFloat(cg.width)
            img.draw(in: NSRect(x: x, y: y + 22, width: cellW, height: min(h, cellH - 22)))
        }
        let label = String(format: "%02d:%02d", Int(time) / 60, Int(time) % 60)
        (label as NSString).draw(at: NSPoint(x: x + 6, y: y + 3),
            withAttributes: [.font: NSFont.boldSystemFont(ofSize: 16), .foregroundColor: NSColor.red])
    }
    sheet.unlockFocus()
    writeJPEG(sheet, outDir + "/" + args[7], quality: 0.6)
    print("sheet", times.count)
} else {
    // thumbs: name=time pairs, width
    let width = CGFloat(Double(args[4])!)
    for pair in args.dropFirst(5) {
        let parts = pair.split(separator: "=")
        let name = String(parts[0]), time = Double(parts[1])!
        if let cg = frame(time, width: width) {
            writeJPEG(NSImage(cgImage: cg, size: NSSize(width: cg.width, height: cg.height)),
                      outDir + "/" + name, quality: 0.78)
            print(name)
        }
    }
}

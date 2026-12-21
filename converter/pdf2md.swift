import Foundation
import PDFKit

guard CommandLine.arguments.count > 1 else {
    fputs("用法: swift pdf2md.swift <PDF文件路径> [输出TXT/MD路径]\n", stderr)
    exit(1)
}

let inputPath = CommandLine.arguments[1]
let fileURL = URL(fileURLWithPath: inputPath)

guard let pdfDocument = PDFDocument(url: fileURL) else {
    fputs("错误: 无法打开 PDF 文件: \(inputPath)\n", stderr)
    exit(1)
}

let pageCount = pdfDocument.pageCount
var fullText = ""

for pageIndex in 0..<pageCount {
    guard let page = pdfDocument.page(at: pageIndex) else { continue }
    if let pageString = page.string {
        let trimmed = pageString.trimmingCharacters(in: .whitespacesAndNewlines)
        if !trimmed.isEmpty {
            fullText += "<!-- Page \(pageIndex + 1) -->\n\n"
            fullText += trimmed
            fullText += "\n\n"
        }
    }
}

if CommandLine.arguments.count > 2 {
    let outputPath = CommandLine.arguments[2]
    do {
        try fullText.write(toFile: outputPath, atomically: true, encoding: .utf8)
        print("[✓] 成功提取 \(pageCount) 页 PDF 内容至: \(outputPath)")
    } catch {
        fputs("错误: 写入文件失败: \(error)\n", stderr)
        exit(1)
    }
} else {
    print(fullText)
}

// The caller provides JSON only. Never evaluate any text in the signed sheet.
#let sheet = json(bytes(sys.inputs.sheet))
#let ink = rgb("142638")
#let teal = rgb("007660")
#let muted = rgb("465b6f")
#let hairline = 0.45pt + rgb("d7e2e7")
#set document(title: "Settlement close · " + sheet.title, author: "Sangam")
#set text(
  font: ("Noto Sans", "Noto Sans Devanagari"), fallback: false,
  size: 9pt, fill: ink, ligatures: false, hyphenate: false,
)
#set par(leading: 0.55em, spacing: 5pt)
#set block(spacing: 5pt)
// Long references can have no natural word boundary. Split only those words
// that do not fit one column. Keep the currency symbol, sign and digits together.
#let fit(value, width) = context {
  let words = value.split(" ")
  for (index, word) in words.enumerate() {
    if index > 0 { " " }
    let w = measure(text(word)).width
    if word.contains("₹") {
      let size = text.size * calc.min(1, width / w)
      assert(size >= 6pt, message: "Amount too wide for the approved layout")
      box(text(size: size, word))
    } else if w <= width {
      word
    } else {
      let part = ""
      for glyph in word.clusters() {
        if measure(text(part + glyph)).width > width {
          part
          linebreak()
          part = ""
        }
        part += glyph
      }
      part
    }
  }
}

#set page(
  paper: "a4",
  margin: (x: 42pt, top: 78pt, bottom: 72pt),
  header-ascent: 16pt,
  footer-descent: 15pt,
  header: [
    #text(size: 17pt, fill: teal, weight: "bold")[Sangam]
    #h(1fr)
    #text(size: 8pt, fill: muted)[#sheet.title  /  APPROVED CLOSE  /  #sheet.classification]
    #v(4pt)
    #line(length: 100%, stroke: hairline)
  ],
  footer: [
    #set text(size: 7.5pt, fill: muted)
    #line(length: 100%, stroke: hairline)
    #v(2pt)
    #grid(columns: (1fr, 85pt), column-gutter: 7pt,
      [Snapshot SHA-256   #sheet.digest],
      align(right)[Page #context counter(page).display("1 / 1", both: true)],
    )
    #v(1pt)
    Export ID  #sheet.export
    #v(1pt)
    #fit(sheet.recipient, 510pt)
  ],
)

#let details(item) = {
  set text(size: 8pt)
  let cell(i, value) = table.cell(
    breakable: false,
    align: if i in item.numeric { right } else { left },
    fit(value, item.widths.at(i) * 1pt - 9pt),
  )
  table(
    columns: item.widths.map(w => w * 1pt),
    inset: (x: 4pt, y: 5pt),
    stroke: (x: none, y: hairline),
    fill: (_, y) => if y == 0 { rgb("e8f3f0") } else if calc.even(y) { rgb("f7fafb") },
    table.header(..item.header.enumerate().map(((i, title)) => table.cell(
      align: if i in item.numeric { right } else { left },
      text(weight: "bold", fill: muted, title),
    ))),
    ..item.rows.map(row => row.enumerate().map(((i, value)) => cell(i, value))).flatten(),
  )
}

#text(size: 10pt, fill: muted, weight: "bold", fit(sheet.site, 510pt))
#v(1pt)
#heading(level: 1, outlined: false)[#text(size: 20pt, fit(sheet.title, 510pt))]
#text(size: 10pt, weight: "bold", fill: teal, fit(sheet.status, 510pt))
#v(2pt)
#fit(sheet.signed, 510pt)
#if sheet.identity != "" {
  block(text(size: 7.5pt, fill: muted, sheet.identity))
}
#if sheet.legacy {
  block(strong[Legacy close. Reconcile missing line proof and bank references with the original sources.])
}

#for section in sheet.sections {
  block(above: 14pt, below: 6pt, sticky: true,
    heading(level: 2, text(size: 11pt, weight: "bold", fill: teal, section.title)),
  )
  for item in section.items {
    if "header" in item {
      details(item)
    } else if item.emphasis {
      block(text(weight: "bold", fit(item.text, 510pt)))
    } else {
      block(text(size: 8pt, fill: muted, fit(item.text, 510pt)))
    }
  }
}

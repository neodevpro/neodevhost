# RFC 3492 punycode validation, used by validate.awk for xn-- labels.
#
# This is a decoder plus the basic Unicode sanity checks IDNA requires
# (surrogates, noncharacters, controls). It does not implement the full
# IDNA2008 contextual/Bidi rules; idn2/idn still handles Unicode input.

function punycode_digit(ch) {
  if (ch >= "0" && ch <= "9") return ch + 26
  if (ch >= "a" && ch <= "z") return index("abcdefghijklmnopqrstuvwxyz", ch) - 1
  if (ch >= "A" && ch <= "Z") return index("ABCDEFGHIJKLMNOPQRSTUVWXYZ", ch) - 1
  return -1
}

function punycode_adapt(delta, points, first,   k) {
  delta = first ? int(delta / 700) : int(delta / 2)
  delta += int(delta / points)
  k = 0
  while (delta > 455) {
    delta = int(delta / 35)
    k += 36
  }
  return k + int((36 * delta) / (delta + 38))
}

# 1 when the label decodes to valid non-ASCII code points, 0 otherwise.
function punycode_ok(label,   s, n, i, p, basic, encoded, pos, ch, digit, oldi, w, k,
                    t, out, bias, code) {
  if (substr(label, 1, 4) != "xn--") return 0
  s = substr(label, 5)
  if (s == "") return 0

  p = 0
  for (i = 1; i <= length(s); i++) {
    if (substr(s, i, 1) == "-") p = i
  }
  if (p > 0) {
    basic = substr(s, 1, p - 1)
    encoded = substr(s, p + 1)
  } else {
    basic = ""
    encoded = s
  }
  if (encoded == "") return 0

  for (i = 1; i <= length(basic); i++) {
    ch = substr(basic, i, 1)
    if (ch !~ /^[a-z0-9-]$/) return 0
  }

  n = 128
  i = 0
  bias = 72
  out = length(basic)
  for (pos = 1; pos <= length(encoded); ) {
    oldi = i
    w = 1
    for (k = 36; ; k += 36) {
      if (pos > length(encoded)) return 0
      ch = substr(encoded, pos, 1)
      pos++
      digit = punycode_digit(ch)
      if (digit < 0) return 0
      i += digit * w
      if (i > 2147483647) return 0
      t = (k <= bias) ? 1 : ((k >= bias + 26) ? 26 : k - bias)
      if (digit < t) break
      w *= 36 - t
      if (w > 2147483647) return 0
    }

    out++
    bias = punycode_adapt(i - oldi, out, oldi == 0)
    n += int(i / out)
    i = i % out
    code = n

    if (code > 1114111) return 0
    if (code >= 55296 && code <= 57343) return 0
    if (code < 160) return 0
    if (code >= 64976 && code <= 65007) return 0
    if ((code % 65536) == 65534 || (code % 65536) == 65535) return 0
    i++
  }
  return 1
}

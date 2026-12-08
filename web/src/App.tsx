import { Children, Fragment, isValidElement, memo, useEffect, useRef, useState, type ReactNode } from "react"
import ReactMarkdown from "react-markdown"
import remarkGfm from "remark-gfm"
import remarkCjkFriendly from "remark-cjk-friendly"   // lets **粗体** end next to Chinese punctuation, e.g. **驾驶（船）**检定
import remarkBreaks from "remark-breaks"
import rehypeHighlight from "rehype-highlight"
import remarkMath from "remark-math"
import rehypeKatex from "rehype-katex"
import "katex/dist/katex.min.css"
import { ArrowUp, Check, ChevronsUpDown, CornerUpLeft, FileText, LoaderCircle, Paperclip, Plus, Settings, SmilePlus, Square, X } from "lucide-react"
import { Avatar, AvatarFallback, AvatarImage } from "@/components/ui/avatar"
import { Button } from "@/components/ui/button"
import { Command, CommandEmpty, CommandGroup, CommandInput, CommandItem, CommandList } from "@/components/ui/command"
import { Dialog, DialogContent, DialogTitle, DialogTrigger } from "@/components/ui/dialog"
import { Popover, PopoverAnchor, PopoverContent, PopoverTrigger } from "@/components/ui/popover"
import { Textarea } from "@/components/ui/textarea"
import { Input } from "@/components/ui/input"
import { Tooltip, TooltipContent, TooltipProvider, TooltipTrigger } from "@/components/ui/tooltip"

type Msg = { id: number; who: string; text: string; ts: string; day?: string; mentions?: string[]; images?: string[]; reply_to?: number; files?: FileRef[]; routed?: { to: string[]; why: string }; whisper?: string[]; reactions: Record<string, string[]> }
type Member = { id: string; name: string; human: boolean; driven: boolean; avatar: string | null; former?: boolean
  adapter?: string | null; role?: string | null; model?: string | null; effort?: string | null; models?: string[]; efforts?: string[]; catalog?: { id: string; name: string; efforts?: string[] }[]
  session?: string | null; keywords?: string[]; online?: boolean; model_default?: string | null; effort_default?: string | null; base_name?: string | null }
type Command = { name: string; usage: string; about: string }
type FileRef = { url: string; name: string; size: number }
type Group = { title: string; default_agent?: string; rules: string; shared_dir: string; adapter_types: string[] }
type Board = { title?: string; text?: string; image?: string; by?: string; at?: string }
type Status = { busy: boolean; phase: string; since: number }
type Act = { ts: string; text: string }

// Filled from /api/state on every poll; members can be added and removed while the page is open.
let MEMBERS: Record<string, Member> = {}
let COMMANDS: Command[] = []
let HUMAN = ""
const EMOJIS = ["👍", "✅", "👀", "❤️", "🤔", "🎉"]
const name = (who: string) => MEMBERS[who]?.name ?? who
// Uploaded images have a small server-made version for the list; remote images are used as they are.
const thumbOf = (u: string) => (u.startsWith("uploads/") ? `${u}?thumb` : u)
const isVideo = (u: string) => /\.(mp4|webm|mov)$/i.test(u)
const minutes = (ts: string) => { const [h, m] = ts.split(":").map(Number); return h * 60 + m }
// Shared horizontal frame: header, messages and composer line up on every screen width.
// Messages and the composer share one centred column, so text and input line up on any width;
// the header spans the full width (name at the left edge, settings at the right).
const FRAME = "mx-auto w-full max-w-[52rem] px-4 sm:px-6"
const BAR = "w-full px-4 sm:px-6"

function Face({ id, className = "size-9" }: { id: string; className?: string }) {
  const m = MEMBERS[id]
  return (
    <Avatar className={className}>
      {m?.avatar && <AvatarImage src={m.avatar} alt={m.name} className="object-cover" />}
      <AvatarFallback className="bg-muted text-xs font-medium text-muted-foreground">{(m?.name ?? id).slice(0, 1).toUpperCase()}</AvatarFallback>
    </Avatar>
  )
}

// Highlight @mentions inside plain text nodes; code spans and blocks are left untouched.
function mentions(children: ReactNode): ReactNode {
  const words = Object.values(MEMBERS).flatMap((m) => [m.id, m.name]).map((w) => w.replace(/[.*+?^${}()|[\]\\]/g, "\\$&"))
  if (!words.length) return children
  const re = new RegExp(`(@(?:${words.join("|")}))`, "gi")
  return Children.map(children, (c) => {
    if (typeof c !== "string") return isValidElement(c) ? c : c
    return c.split(re).map((p, i) => (i % 2 ? <span key={i} className="font-medium text-brand">{p}</span> : <Fragment key={i}>{p}</Fragment>))
  })
}

// Full-screen image viewer with its own pinch, drag, double-tap and wheel zoom; the page itself never zooms.
function Viewer({ src, onClose }: { src: string; onClose: () => void }) {
  const [t, setT] = useState({ s: 1, x: 0, y: 0 })
  const pts = useRef(new Map<number, { x: number; y: number }>())
  const start = useRef<{ t: typeof t; d: number; cx: number; cy: number } | null>(null)
  const lastTap = useRef(0)
  const moved = useRef(false)
  const clamp = (s: number) => Math.min(6, Math.max(1, s))
  const begin = () => {
    const p = [...pts.current.values()]
    const cx = p.reduce((a, q) => a + q.x, 0) / p.length, cy = p.reduce((a, q) => a + q.y, 0) / p.length
    start.current = { t, d: p.length > 1 ? Math.hypot(p[0].x - p[1].x, p[0].y - p[1].y) : 0, cx, cy }
  }
  return (
    <div className="fixed inset-0 z-50 touch-none bg-black/92 select-none" onWheel={(e) => setT((v) => {
      const s = clamp(v.s * Math.exp(-e.deltaY / 300)); return s === 1 ? { s, x: 0, y: 0 } : { ...v, s } })}
      onPointerDown={(e) => { e.currentTarget.setPointerCapture(e.pointerId); pts.current.set(e.pointerId, { x: e.clientX, y: e.clientY }); moved.current = false; begin() }}
      onPointerMove={(e) => {
        if (!pts.current.has(e.pointerId) || !start.current) return
        pts.current.set(e.pointerId, { x: e.clientX, y: e.clientY })
        const p = [...pts.current.values()], st = start.current
        const cx = p.reduce((a, q) => a + q.x, 0) / p.length, cy = p.reduce((a, q) => a + q.y, 0) / p.length
        if (Math.hypot(cx - st.cx, cy - st.cy) > 4) moved.current = true
        const s = p.length > 1 && st.d ? clamp(st.t.s * Math.hypot(p[0].x - p[1].x, p[0].y - p[1].y) / st.d) : st.t.s
        if (p.length > 1) moved.current = true
        setT(s === 1 && p.length > 1 ? { s, x: 0, y: 0 } : { s, x: st.t.x + cx - st.cx, y: st.t.y + cy - st.cy })
      }}
      onPointerUp={(e) => {
        pts.current.delete(e.pointerId)
        if (pts.current.size) { begin(); return }
        start.current = null
        setT((v) => (v.s === 1 ? { s: 1, x: 0, y: 0 } : v))
        if (moved.current) return
        const now = Date.now()
        if (now - lastTap.current < 300) { setT((v) => (v.s > 1 ? { s: 1, x: 0, y: 0 } : { s: 2.5, x: 0, y: 0 })); lastTap.current = 0 }
        else { lastTap.current = now; setTimeout(() => { if (lastTap.current === now && t.s === 1) onClose() }, 300) }
      }}
      onPointerCancel={(e) => { pts.current.delete(e.pointerId); start.current = null }}>
      {/* The thumbnail shows at once; the full image (often several MB) covers it when it has loaded. */}
      <div className="absolute inset-0 will-change-transform"
        style={{ transform: `translate(${t.x}px, ${t.y}px) scale(${t.s})`, transition: start.current ? "none" : "transform 200ms ease-out" }}>
        <img src={thumbOf(src)} alt="" draggable={false} className="absolute inset-0 size-full object-contain" />
        <img src={src} alt="图片" draggable={false} className="absolute inset-0 size-full object-contain" />
      </div>
      <button aria-label="关闭" onPointerDown={(e) => e.stopPropagation()} onPointerUp={(e) => { e.stopPropagation(); onClose() }}
        className="absolute top-[max(env(safe-area-inset-top),0.75rem)] right-3 grid size-9 place-items-center rounded-full bg-white/15 text-white backdrop-blur"><X className="size-5" /></button>
    </div>
  )
}

function Zoom({ src, fill }: { src: string; fill?: boolean }) {
  const [open, setOpen] = useState(false)
  return (
    <Dialog open={open} onOpenChange={setOpen}>
      <DialogTrigger asChild>
        <button className={`block overflow-hidden rounded-xl border bg-muted outline-none focus-visible:ring-2 focus-visible:ring-ring ${fill ? "w-full" : ""}`}>
          <img src={thumbOf(src)} alt="图片" loading="lazy" className={`${fill ? "w-full" : "max-h-72 max-w-full"} object-cover transition-transform duration-300 hover:scale-[1.015] motion-reduce:transition-none`} />
        </button>
      </DialogTrigger>
      <DialogContent showCloseButton={false} className="fixed inset-0 top-0 left-0 h-dvh w-screen max-w-none translate-x-0 translate-y-0 rounded-none border-0 bg-transparent p-0 shadow-none ring-0 sm:max-w-none">
        <DialogTitle className="sr-only">查看图片</DialogTitle>
        <Viewer src={src} onClose={() => setOpen(false)} />
      </DialogContent>
    </Dialog>
  )
}

function Media({ urls }: { urls: string[] }) {
  return (
    <div className="mt-2 flex flex-wrap gap-2">
      {urls.map((u) => u.replace(/^\//, "")).map((u) => isVideo(u)
        // #t=0.1 makes iOS draw the first frame as a poster; the video itself loads only when played.
        ? <video key={u} src={`${u}#t=0.1`} controls playsInline preload="metadata" className="max-h-80 w-full max-w-md rounded-xl border bg-black" />
        : <Zoom key={u} src={u} />)}
    </div>
  )
}

type HNode = { type: string; tagName?: string; value?: string; properties?: { className?: string[] }; children?: HNode[] }
const PUNCT = /^[，。；：、）！？”,.;:)!?]+/
// Put the punctuation right after an inline formula into the formula's last unbreakable box, so a comma never
// starts a line; the formula can still wrap at its own break points before that box.
function glueMathPunct() {
  const lastBase = (n: HNode): HNode | undefined => {
    const html = n.children?.find((c) => c.properties?.className?.includes("katex-html"))
    return html?.children?.filter((c) => c.properties?.className?.includes("base")).at(-1)
  }
  const visit = (node: HNode) => {
    node.children?.forEach((c, i) => {
      const next = node.children![i + 1]
      const m = next?.type === "text" && next.value ? next.value.match(PUNCT) : null
      const base = c.type === "element" && c.properties?.className?.includes("katex") ? lastBase(c) : undefined
      if (m && base) {
        base.children!.push({ type: "element", tagName: "span", properties: { className: ["math-punct"] }, children: [{ type: "text", value: m[0] }] })
        next!.value = next!.value!.slice(m[0].length)
      } else visit(c)
    })
  }
  return (tree: HNode) => visit(tree)
}

function Text({ text }: { text: string }) {
  return (
    <div className="msg-text prose prose-neutral max-w-none dark:prose-invert prose-pre:bg-muted prose-pre:text-foreground prose-code:before:content-none prose-code:after:content-none prose-headings:font-semibold prose-headings:tracking-tight">
      <ReactMarkdown
        remarkPlugins={[remarkGfm, remarkCjkFriendly, remarkBreaks, remarkMath]}
        rehypePlugins={[rehypeKatex, glueMathPunct, rehypeHighlight]}
        components={{
          p: ({ children }) => <p>{mentions(children)}</p>,
          li: ({ children }) => <li>{mentions(children)}</li>,
          a: ({ href, children }) => <a href={href} target="_blank" rel="noreferrer">{children}</a>,
          // A dice command quoted in a message (`/骰 1d100`) rolls when clicked, instead of being copied into the box.
          code: ({ className, children }) => {
            const cmd = String(children)
            return !className && /^\/(骰|roll)(\s+\S+)?$/.test(cmd)
              ? <button type="button" title="点一下掷骰" onClick={() => api("api/send", { text: cmd })}
                  className="not-prose mx-0.5 inline-flex items-center gap-1 rounded-md border border-brand/40 bg-brand/10 px-1.5 py-px align-baseline font-mono text-[0.85em] text-brand hover:bg-brand/20 active:scale-95">🎲 {cmd}</button>
              : <code className={className}>{children}</code>
          },
          img: ({ src, alt }) => (typeof src === "string" ? <span className="not-prose my-1 inline-block max-w-full"><Zoom src={src} />
            {alt && <span className="mt-1 block text-xs text-muted-foreground">{alt}</span>}</span> : null),
        }}
      >{text}</ReactMarkdown>
    </div>
  )
}

// The composer registers itself here, so a row's reply button can set what the next message answers.
let startReply: (m: Msg) => void = () => {}
// Same for files dropped anywhere on the page.
let dropFiles: (files: FileList) => void = () => {}
const fmtSize = (n: number) => (n > 1 << 20 ? `${(n / (1 << 20)).toFixed(1)} MB` : `${Math.max(1, Math.round(n / 1024))} KB`)

function Files({ files }: { files: FileRef[] }) {
  return (
    <div className="mt-2 flex flex-wrap gap-2">
      {files.map((f) => (
        <a key={f.url} href={`${f.url}?name=${encodeURIComponent(f.name)}`} download={f.name}
          className="flex max-w-xs items-center gap-2.5 rounded-xl border bg-card px-3 py-2 hover:bg-accent">
          <FileText className="size-5 shrink-0 text-brand" />
          <span className="min-w-0"><span className="block truncate text-sm">{f.name}</span><span className="block text-xs text-muted-foreground">{fmtSize(f.size)}</span></span>
        </a>
      ))}
    </div>
  )
}

const api = (path: string, body: object) =>
  fetch(path, { method: "POST", body: JSON.stringify({ who: HUMAN, ...body }) }).then(async (r) => {
    const j = await r.json().catch(() => ({})); if (!r.ok) throw new Error(j.error || r.statusText); return j
  })

const react = (target: number, emoji: string) =>
  fetch("api/react", { method: "POST", body: JSON.stringify({ who: HUMAN, target, emoji }) })

function Divider({ children }: { children: ReactNode }) {
  return (
    <div className="flex items-center gap-3 py-3 text-xs text-muted-foreground">
      <span className="h-px flex-1 bg-border" />{children}<span className="h-px flex-1 bg-border" />
    </div>
  )
}

// A line from the chat itself (command results, joins). Commands answer in Markdown, e.g. a bold dice total.
function SystemLine({ text }: { text: string }) {
  return (
    <div className="flex items-center gap-3 py-3 text-xs text-muted-foreground">
      <span className="h-px flex-1 bg-border" />
      <div className="max-w-[80%] text-center [&_code]:rounded [&_code]:bg-muted [&_code]:px-1 [&_p]:my-0.5 [&_strong]:text-sm [&_strong]:text-foreground">
        <ReactMarkdown remarkPlugins={[remarkGfm, remarkCjkFriendly, remarkBreaks]}>{text}</ReactMarkdown>
      </div>
      <span className="h-px flex-1 bg-border" />
    </div>
  )
}

// One message. Polling keeps unchanged messages as the same objects, so memo skips them.
// A compact row continues the previous sender's turn: no avatar or name, time shown on hover.
const Row = memo(function Row({ m, compact, fresh, quote }: { m: Msg; compact: boolean; fresh: boolean; quote?: string }) {
  if (!MEMBERS[m.who]) return <SystemLine text={m.text} />
  return (
    <div className={`group relative flex gap-2.5 sm:gap-3 ${compact ? "mt-0.5" : "mt-5"} ${fresh ? "msg-in" : ""}`}>
      <div className="w-8 shrink-0 sm:w-9">
        {compact
          ? <span className="block pt-1 text-right text-[10px] tabular-nums text-muted-foreground opacity-0 transition-opacity group-hover:opacity-100">{m.ts}</span>
          : <Face id={m.who} className="size-8 sm:size-9" />}
      </div>
      {/* Right padding keeps the emoji button off the text, also on rows without a name line. */}
      <div className="min-w-0 flex-1 pr-14">
        {!compact && (
          <div className="flex items-baseline gap-2">
            <span className="text-[15px] font-semibold">{name(m.who)}</span>
            <span className="text-xs tabular-nums text-muted-foreground">{m.ts}</span>
            <span className="text-xs tabular-nums text-muted-foreground/60">#{m.id}</span>
            {m.whisper && <span className="rounded-full bg-brand/10 px-2 text-xs text-brand">悄悄话给 {m.whisper.map(name).join("、")}</span>}
          </div>
        )}
        {quote && <p className="mt-0.5 flex items-center gap-1 truncate text-xs text-muted-foreground"><CornerUpLeft className="size-3 shrink-0" />{quote}</p>}
        {m.text && <Text text={m.text} />}
        {!!m.images?.length && <Media urls={m.images} />}
        {!!m.files?.length && <Files files={m.files} />}
        {m.who === HUMAN && m.routed && (
          <p className="mt-1 text-xs text-muted-foreground/80">
            {m.routed.why === "判断中" ? "正在判断该谁回复…" : m.routed.to.length ? <>→ {m.routed.to.map(name).join("、")} · {m.routed.why}</> : m.routed.why}
          </p>)}
        {Object.keys(m.reactions).length > 0 && (
          <div className="mt-1.5 flex flex-wrap gap-1.5">
            {Object.entries(m.reactions).map(([e, who]) => (
              <Tooltip key={e}>
                <TooltipTrigger asChild>
                  <button onClick={() => react(m.id, e)}
                    className={`inline-flex h-7 items-center gap-1.5 rounded-full border px-2.5 text-xs transition-colors ${who.includes(HUMAN) ? "border-brand/35 bg-brand/10" : "bg-card hover:bg-accent"}`}>
                    <span className="text-sm leading-none">{e}</span><span className="text-muted-foreground">{who.map(name).join("、")}</span>
                  </button>
                </TooltipTrigger>
                <TooltipContent>{who.map(name).join("、")} 回应了 {e}</TooltipContent>
              </Tooltip>
            ))}
          </div>
        )}
      </div>
      <Button variant="ghost" size="icon" aria-label="回复这条" onClick={() => startReply(m)}
        className="absolute top-0 right-7 size-7 rounded-full text-muted-foreground opacity-0 transition-opacity group-hover:opacity-100 focus-visible:opacity-100 [@media(hover:none)]:hidden">
        <CornerUpLeft className="size-4" />
      </Button>
      <Popover>
        <PopoverTrigger asChild>
          <Button variant="ghost" size="icon" aria-label="添加表情回应"
            className="absolute top-0 right-0 size-7 rounded-full text-muted-foreground opacity-0 transition-opacity group-hover:opacity-100 focus-visible:opacity-100 data-[state=open]:opacity-100 [@media(hover:none)]:opacity-40">
            <SmilePlus className="size-4" />
          </Button>
        </PopoverTrigger>
        <PopoverContent align="end" className="flex w-auto gap-0.5 rounded-full p-1">
          {EMOJIS.map((e) => (
            <Button key={e} variant="ghost" size="icon" className="size-8 rounded-full text-lg" onClick={() => react(m.id, e)}>{e}</Button>
          ))}
        </PopoverContent>
      </Popover>
    </div>
  )
})

// One line above the input, like Discord's typing indicator: who is working and on what, no avatars.
// The strip keeps its height when empty so the list does not jump as agents start and stop.
function Typing({ busy, status, activity, deciding }: { busy: string[]; status: Record<string, Status>; activity: Record<string, Act[]>; deciding: boolean }) {
  const one = busy.length === 1 ? busy[0] : null
  const act = one ? (activity[one] ?? []).at(-1)?.text : undefined
  return (
    <div className="flex h-6 items-center gap-1.5 px-1 text-xs text-muted-foreground" aria-live="polite">
      {deciding && !busy.length && <>
        <span className="flex shrink-0 gap-0.5 text-brand">{[0, 1, 2].map((i) => <span key={i} className="typing-dot size-1 rounded-full bg-current" style={{ animationDelay: `${i * 0.18}s` }} />)}</span>
        <span>正在判断该谁回复</span></>}
      {busy.length > 0 && <>
        <span className="flex shrink-0 gap-0.5 text-brand">{[0, 1, 2].map((i) => <span key={i} className="typing-dot size-1 rounded-full bg-current" style={{ animationDelay: `${i * 0.18}s` }} />)}</span>
        <span className="truncate">
          {one
            ? <><b className="font-medium text-foreground/80">{name(one)}</b> {status[one]?.phase || "处理中"}{act && <span className="font-mono opacity-80"> · {act}</span>}</>
            : <><b className="font-medium text-foreground/80">{busy.map(name).join("、")}</b> 正在处理</>}
        </span>
      </>}
    </div>
  )
}

type Pending = { key: string; preview: string; kind: "image" | "video" | "file"; name: string; size: number; url?: string }

// The input box keeps its own state, so typing re-renders only this component, not the message list.
const Composer = memo(function Composer({ agents }: { agents: string[] }) {
  const [text, setText] = useState("")
  const [mention, setMention] = useState<string | null>(null)
  const [pending, setPending] = useState<Pending[]>([])
  const [error, setError] = useState("")
  const [reply, setReply] = useState<Msg | null>(null)
  const [quiet, setQuiet] = useState(false)   // "只发群里": post without asking any agent
  const [route, setRoute] = useState<{ to: string[]; why: string; command?: string }>({ to: [], why: "" })
  const fileInput = useRef<HTMLInputElement>(null)
  const box = useRef<HTMLTextAreaElement>(null)
  const uploading = pending.some((p) => !p.url)
  useEffect(() => { startReply = (m) => { setReply(m); box.current?.focus() }; dropFiles = (fs) => upload(fs) }, [])   // eslint-disable-line
  // Ask the server who this message would go to, so the sender sees it before sending.
  useEffect(() => {
    if (!text.trim() && !reply) { setRoute({ to: [], why: "" }); return }
    const t = setTimeout(() => {
      fetch(`api/route?text=${encodeURIComponent(text)}${reply ? `&reply_to=${reply.id}` : ""}`).then((r) => r.json()).then(setRoute).catch(() => {})
    }, 250)
    return () => clearTimeout(t)
  }, [text, reply])

  const upload = (files: FileList | File[]) => {
    for (const f of Array.from(files)) {
      const key = crypto.randomUUID()
      const kind = /^image\/(png|jpeg|webp|gif)$/.test(f.type) ? "image" : /^video\/(mp4|webm|quicktime)$/.test(f.type) ? "video" : "file"
      setPending((p) => [...p, { key, preview: kind === "file" ? "" : URL.createObjectURL(f), kind, name: f.name, size: f.size }])
      fetch("api/upload", { method: "POST", headers: { "Content-Type": f.type || "application/octet-stream", "X-Filename": encodeURIComponent(f.name) }, body: f })
        .then(async (r) => { const j = await r.json(); if (!r.ok) throw new Error(j.error); return j.url as string })
        .then((url) => setPending((p) => p.map((x) => (x.key === key ? { ...x, url } : x))))
        .catch((e) => { setError(`上传失败：${e.message || e}`); setPending((p) => p.filter((x) => x.key !== key)) })
    }
  }
  const send = async () => {
    const t = text.trim()
    if ((!t && !pending.length) || uploading) return
    const images = pending.filter((p) => p.kind !== "file").map((p) => p.url!)
    const attachments = pending.filter((p) => p.kind === "file").map((p) => ({ url: p.url!, name: p.name, size: p.size }))
    const body = { who: HUMAN, text: t, images, attachments, reply_to: reply?.id, ...(quiet ? { to: [] } : {}) }
    setText(""); setPending([]); setError(""); setReply(null); setQuiet(false)
    await fetch("api/send", { method: "POST", body: JSON.stringify(body) })
  }
  const pick = (id: string) => {
    setText((t) => t.replace(/@\S*$/, "") + `@${name(id)} `)
    setMention(null)
    box.current?.focus()
  }
  const matches = mention === null ? [] : agents.filter((a) => name(a).toLowerCase().startsWith(mention.toLowerCase()))
  // Typing "/" at the start lists the chat commands; picking one fills in its name.
  const cmdQuery = text.match(/^\/(\S*)$/)?.[1]
  const cmds = cmdQuery === undefined ? [] : COMMANDS.filter((c) => c.name.startsWith(cmdQuery))
  const pickCmd = (c: Command) => { setText(`/${c.name} `); box.current?.focus() }

  return (
    <Popover open={matches.length > 0 || cmds.length > 0} onOpenChange={(o) => { if (!o) setMention(null) }}>
      <PopoverAnchor asChild>
        <div className="rounded-2xl border bg-card shadow-[0_1px_2px_oklch(0_0_0/0.04),0_4px_16px_-8px_oklch(0_0_0/0.08)] transition-[border-color,box-shadow] focus-within:border-brand/40 focus-within:shadow-[0_0_0_3px_var(--ring)]">
          {pending.length > 0 && (
            <div className="flex gap-2 overflow-x-auto px-3 pt-3">
              {pending.map((p) => (
                <div key={p.key} className="relative shrink-0">
                  {p.kind === "video" ? <video src={p.preview} muted playsInline className="size-16 rounded-lg border object-cover" />
                    : p.kind === "image" ? <img src={p.preview} alt="待发送" className="size-16 rounded-lg border object-cover" />
                    : <span className="flex h-16 w-40 items-center gap-2 rounded-lg border px-2.5"><FileText className="size-5 shrink-0 text-brand" />
                        <span className="min-w-0 text-xs"><span className="block truncate">{p.name}</span><span className="text-muted-foreground">{fmtSize(p.size)}</span></span></span>}
                  {!p.url && <span className="absolute inset-0 grid place-items-center rounded-lg bg-background/60"><LoaderCircle className="size-4 animate-spin" /></span>}
                  <button aria-label="移除" onClick={() => setPending((x) => x.filter((y) => y.key !== p.key))}
                    className="absolute -top-1.5 -right-1.5 grid size-5 place-items-center rounded-full border bg-card shadow-sm"><X className="size-3" /></button>
                </div>
              ))}
            </div>
          )}
          {error && <p className="px-4 pt-2 text-xs text-destructive">{error}</p>}
          {reply && (
            <div className="flex items-center gap-1.5 px-3.5 pt-2 text-xs text-muted-foreground">
              <CornerUpLeft className="size-3 shrink-0" />
              <span className="truncate">回复 <b className="font-medium text-foreground/80">{name(reply.who)}</b>：{reply.text.slice(0, 60)}</span>
              <button aria-label="取消回复" onClick={() => setReply(null)} className="ml-auto shrink-0"><X className="size-3.5" /></button>
            </div>
          )}
          {(text.trim() || reply) && (
            <div className="flex items-center gap-2 px-3.5 pt-2 text-xs text-muted-foreground">
              <span className="truncate">
                {route.command ? <>将执行 <code className="text-brand">{route.command}</code></> : quiet ? "只发到群里，不叫任何人" : route.to.length ? <>将交给 <b className="font-medium text-brand">{route.to.map(name).join("、")}</b>{route.why && ` · ${route.why}`}</> : (route.why ? `不叫任何人 · ${route.why}` : "不叫任何人")}
              </span>
              {route.to.length > 0 && (
                <button onClick={() => setQuiet((q) => !q)} className="ml-auto shrink-0 rounded-full border px-2 py-0.5 hover:bg-accent">{quiet ? "改回自动" : "只发群里"}</button>
              )}
            </div>
          )}
          <div className="flex items-end gap-1 p-1.5">
            <input ref={fileInput} type="file" multiple hidden onChange={(e) => { if (e.target.files) upload(e.target.files); e.target.value = "" }} />
            <Button variant="ghost" size="icon" aria-label="发送文件" className="size-9 shrink-0 rounded-full text-muted-foreground" onClick={() => fileInput.current?.click()}>
              <Paperclip className="size-[18px]" />
            </Button>
            <Textarea
              ref={box}
              value={text}
              rows={1}
              onPaste={(e) => { const fs = Array.from(e.clipboardData.files); if (fs.length) { e.preventDefault(); upload(fs) } }}
              onChange={(e) => {
                setText(e.target.value)
                const m = e.target.value.match(/(?:^|\s)@(\S*)$/)
                setMention(m ? m[1] : null)
              }}
              onKeyDown={(e) => {
                if (matches.length && (e.key === "Tab" || e.key === "Enter")) { e.preventDefault(); pick(matches[0]); return }
                if (cmds.length && (e.key === "Tab" || (e.key === "Enter" && cmdQuery !== cmds[0].name))) { e.preventDefault(); pickCmd(cmds[0]); return }
                if (e.key === "Escape") { setMention(null); return }
                if (e.key === "Enter" && !e.shiftKey && !e.nativeEvent.isComposing && !("ontouchstart" in window)) { e.preventDefault(); send() }
              }}
              placeholder="发消息，@ 提及成员"
              enterKeyHint="enter"
              className="max-h-[min(8.5rem,30dvh)] min-h-9 resize-none overflow-y-auto border-0 bg-transparent px-1.5 py-1.5 text-base shadow-none focus-visible:ring-0 sm:max-h-52 dark:bg-transparent"
            />
            <Button onClick={send} disabled={(!text.trim() && !pending.length) || uploading} aria-label="发送"
              className="size-9 shrink-0 rounded-full bg-brand text-brand-foreground transition-[opacity,transform] hover:bg-brand/90 active:scale-95 disabled:opacity-25">
              <ArrowUp className="size-[18px]" />
            </Button>
          </div>
        </div>
      </PopoverAnchor>
      <PopoverContent align="start" side="top" className="w-64 p-1" onOpenAutoFocus={(e) => e.preventDefault()}>
        <Command>
          <CommandList>
            {cmds.length > 0 && <CommandGroup heading="命令">
              {cmds.map((c) => (
                <CommandItem key={c.name} onSelect={() => pickCmd(c)} className="flex-col items-start gap-0">
                  <span className="font-mono text-xs">{c.usage}</span><span className="text-xs text-muted-foreground">{c.about}</span>
                </CommandItem>
              ))}
            </CommandGroup>}
            {matches.length > 0 && <CommandGroup heading="提及成员">
              {matches.map((a) => (
                <CommandItem key={a} onSelect={() => pick(a)} className="gap-2">
                  <Face id={a} className="size-5" />{name(a)}
                </CommandItem>
              ))}
            </CommandGroup>}
          </CommandList>
        </Command>
      </PopoverContent>
    </Popover>
  )
})

const FIELD = "w-full rounded-lg border bg-card px-2.5 py-1.5 text-sm outline-none focus:border-brand/50"
const secs = (st: Status | undefined, now: number) => Math.max(0, Math.round(now - (st?.since ?? now)))

// One member in the list: avatar with a status dot, name, role, and what it is doing right now.
function MemberItem({ id, st, act, now, onOpen }: { id: string; st?: Status; act?: Act; now: number; onOpen: () => void }) {
  const m = MEMBERS[id]
  const working = !!st?.busy && st.phase !== "已收到消息"
  return (
    <button onClick={onOpen} className="flex w-full items-start gap-2.5 rounded-lg px-2 py-1.5 text-left hover:bg-accent">
      <span className="relative shrink-0">
        <Face id={id} className="size-8" />
        <span className={`absolute -right-0.5 -bottom-0.5 size-2.5 rounded-full ring-2 ring-background ${working ? "animate-pulse bg-emerald-500" : m.human || m.online ? "bg-emerald-500/70" : "bg-muted-foreground/30"}`} />
      </span>
      <span className="min-w-0 flex-1">
        <span className="flex items-baseline gap-1.5"><span className={`truncate text-[15px] font-medium ${m.human || m.online ? "" : "text-muted-foreground"}`}>{m.name}</span>
          {m.base_name && <span className="min-w-0 truncate text-[11px] text-muted-foreground">{m.base_name}</span>}
          {m.adapter && <span className="shrink-0 text-[10px] text-muted-foreground">{m.adapter}</span>}</span>
        <span className="line-clamp-2 text-[13px] text-muted-foreground" title={m.role ?? undefined}>{m.role || (m.human ? "群主" : "未设角色")}</span>
        <span className="block truncate text-xs text-muted-foreground/80">
          {working ? <span className="text-brand">{st!.phase || "处理中"} · {secs(st, now)} 秒{act ? ` · ${act.text}` : ""}</span>
            : m.human ? "" : !m.online ? "离线" : [m.model, m.effort].filter(Boolean).join(" · ") || (m.driven ? "默认模型" : "外接")}
        </span>
      </span>
    </button>
  )
}

function MemberList({ status, activity, now, onOpen, onAdd }: { status: Record<string, Status>; activity: Record<string, Act[]>; now: number; onOpen: (id: string) => void; onAdd: () => void }) {
  const ids = Object.keys(MEMBERS).filter((k) => !MEMBERS[k].former).sort((a, b) => Number(MEMBERS[b].human) - Number(MEMBERS[a].human))
  return (
    <div className="flex flex-col gap-0.5">

      {ids.map((id) => <MemberItem key={id} id={id} st={status[id]} act={(activity[id] ?? []).at(-1)} now={now} onOpen={() => onOpen(id)} />)}
      <button onClick={onAdd} className="mt-1 flex items-center gap-2 rounded-lg px-2 py-1.5 text-sm text-muted-foreground hover:bg-accent"><Plus className="size-4" />添加成员</button>
    </div>
  )
}

// Settings of one member: role for anyone; model, thinking level, stop and remove for agents run from here.
function MemberDialog({ id, st, acts, now, onClose }: { id: string | null; st?: Status; acts: Act[]; now: number; onClose: () => void }) {
  const m = id ? MEMBERS[id] : undefined
  const [role, setRole] = useState(""), [model, setModel] = useState(""), [effort, setEffort] = useState(""), [session, setSession] = useState(""), [err, setErr] = useState(""), [sure, setSure] = useState(false)
  const [sessions, setSessions] = useState<Session[]>([])
  useEffect(() => {
    if (!m) return
    setRole(m.role ?? ""); setModel(m.model ?? ""); setEffort(m.effort ?? ""); setSession(m.session ?? ""); setErr(""); setSure(false); setSessions([])
    if (m.driven && m.adapter) fetch(`api/sessions?type=${m.adapter}`).then((r) => r.json()).then((x) => Array.isArray(x) && setSessions(x)).catch(() => {})
  }, [id])   // eslint-disable-line
  if (!m) return null
  // "" means automatic: the server then picks the configured default (shown as a hint) for each message.
  const save = () => api("api/member", { member: id, role, ...(m.driven ? { model, effort, ...(session && session !== m.session ? { session } : {}) } : {}) })
    .then(onClose).catch((e) => setErr(String(e.message || e)))
  const levels = (model && m.catalog?.find((y) => y.id === model)?.efforts) || m.efforts || []
  const sessOpts = sessionOptions(sessions.some((x) => x.id === m.session) || !m.session ? sessions : [{ id: m.session, title: "当前会话" }, ...sessions])
  return (
    <Dialog open onOpenChange={(o) => { if (!o) onClose() }}>
      <DialogContent className="max-w-md sm:max-w-md [&>*]:min-w-0">
        <DialogTitle className="flex items-center gap-2.5"><Face id={id!} className="size-9" /><span>{m.name}<span className="block text-xs font-normal text-muted-foreground">{m.human ? "群主" : m.adapter ? `${m.adapter} · ${m.session ?? ""}` : "外接成员（通过 API 或 MCP 自己接入）"}</span></span></DialogTitle>
        <label className="flex flex-col gap-1 text-xs text-muted-foreground">角色<textarea value={role} onChange={(e) => setRole(e.target.value)} rows={2} placeholder="例如：审稿人，只挑问题不改稿" className={FIELD} /></label>
        {m.driven && <>
          <div className="flex flex-col gap-1 text-xs text-muted-foreground">模型
            <Combo value={model} onChange={setModel} custom placeholder={`自动：${m.model_default ?? "默认"}`}
              options={[{ value: "", label: "自动", hint: m.model_default ?? undefined }, ...(m.models ?? []).map((x) => {
                const c = m.catalog?.find((y) => y.id === x); return { value: x, label: x, hint: c && c.name !== x ? c.name : undefined } })]} /></div>
          <div className="flex flex-col gap-1.5 text-xs text-muted-foreground">思考强度
            <Segments value={effort} onChange={setEffort} options={[{ value: "", label: "自动", hint: m.effort_default ?? undefined }, ...levels.map((x) => ({ value: x, label: x }))]} />
            {!effort && m.effort_default && <span>自动时：{m.effort_default}</span>}</div>
          <div className="flex flex-col gap-1 text-xs text-muted-foreground">会话
            <Combo value={session} onChange={setSession} options={sessOpts} placeholder="选择会话" empty="本机没有这种会话" /></div>
        </>}
        {st?.busy && st.phase !== "已收到消息" && (
          <div className="rounded-lg bg-muted px-3 py-2 text-xs text-muted-foreground">
            <p className="mb-1 flex items-center"><span className="text-brand">{st.phase || "处理中"} · {secs(st, now)} 秒</span>
              {m.driven && <button onClick={() => api("api/cancel", { agent: id })} className="ml-auto flex items-center gap-1 rounded-full border bg-card px-2 py-0.5"><Square className="size-3" />停止</button>}</p>
            {acts.slice(-5).map((x, i) => <p key={i} className="truncate font-mono" title={x.text}><span className="opacity-60">{x.ts}</span> {x.text}</p>)}
          </div>)}
        {err && <p className="text-xs text-destructive">{err}</p>}
        <div className="flex items-center gap-2">
          {!m.human && <Button variant="ghost" className={sure ? "text-destructive" : "text-muted-foreground"}
            onClick={() => (sure ? api("api/members/remove", { member: id }).then(onClose).catch((e) => setErr(String(e.message || e))) : setSure(true))}>{sure ? "确认移出" : "移出群聊"}</Button>}
          <Button onClick={save} className="ml-auto bg-brand text-brand-foreground hover:bg-brand/90">保存</Button>
        </div>
      </DialogContent>
    </Dialog>
  )
}

type Session = { id: string; title: string; project?: string; updated?: number }
type Option = { value: string; label: string; hint?: string; full?: string }

const ago = (t?: number) => {
  if (!t) return ""
  const s = Date.now() / 1000 - t
  return s < 3600 ? `${Math.max(1, Math.round(s / 60))} 分钟前` : s < 86400 ? `${Math.round(s / 3600)} 小时前` : `${Math.round(s / 86400)} 天前`
}

// A searchable picker in the app's own style (native selects ignore dark mode and cannot search). With `custom`,
// whatever is typed can be used as the value too, for model names the list does not know.
function Combo({ value, onChange, options, placeholder, custom, empty = "没有匹配的选项" }:
  { value: string; onChange: (v: string) => void; options: Option[]; placeholder: string; custom?: boolean; empty?: string }) {
  const [open, setOpen] = useState(false), [q, setQ] = useState("")
  const cur = options.find((o) => o.value === value)
  return (
    <Popover open={open} onOpenChange={(o) => { setOpen(o); if (!o) setQ("") }}>
      <PopoverTrigger asChild>
        <button className={`${FIELD} flex items-center gap-2 text-left`}>
          <span className={`min-w-0 flex-1 truncate ${value ? "" : "text-muted-foreground"}`}>{cur?.label ?? (value || placeholder)}</span>
          <ChevronsUpDown className="size-3.5 shrink-0 text-muted-foreground" />
        </button>
      </PopoverTrigger>
      <PopoverContent align="start" className="w-[var(--radix-popover-trigger-width)] min-w-64 p-0">
        <Command>
          <CommandInput value={q} onValueChange={setQ} placeholder={custom ? "搜索，或直接输入" : "搜索"} />
          <CommandList className="max-h-72">
            <CommandEmpty>{custom && q ? <button className="w-full px-2 py-1.5 text-left" onClick={() => { onChange(q); setOpen(false) }}>使用 “{q}”</button> : empty}</CommandEmpty>
            <CommandGroup>
              {custom && q && !options.some((o) => o.value === q) && (
                <CommandItem value={`__custom ${q}`} onSelect={() => { onChange(q); setOpen(false) }}>使用 “{q}”</CommandItem>)}
              {options.map((o) => (
                <CommandItem key={o.value || "__auto"} value={`${o.label} ${o.value} ${o.full ?? o.hint ?? ""}`} title={o.full} onSelect={() => { onChange(o.value); setOpen(false) }} className="items-start gap-2">
                  <Check className={`mt-0.5 size-3.5 shrink-0 ${o.value === value ? "opacity-100" : "opacity-0"}`} />
                  <span className="min-w-0"><span className="line-clamp-2 break-all">{o.label}</span>{o.hint && <span className="block truncate text-xs text-muted-foreground">{o.hint}</span>}</span>
                </CommandItem>
              ))}
            </CommandGroup>
          </CommandList>
        </Command>
      </PopoverContent>
    </Popover>
  )
}

// A short list of choices as a row of buttons, e.g. thinking levels.
function Segments({ value, onChange, options }: { value: string; onChange: (v: string) => void; options: Option[] }) {
  return (
    <div className="flex flex-wrap gap-1.5">
      {options.map((o) => (
        <button key={o.value || "__auto"} onClick={() => onChange(o.value)} title={o.hint}
          className={`rounded-full border px-3 py-1 text-sm transition-colors ${o.value === value ? "border-brand bg-brand text-brand-foreground" : "bg-card hover:bg-accent"}`}>{o.label}</button>
      ))}
    </div>
  )
}

// Long working directories keep only their last two folders in the list; the full path shows on hover.
const RECENT = 150   // messages rendered at first; older ones load on request
const tailPath = (p?: string) => { const parts = (p ?? "").split("/").filter(Boolean); return parts.length > 2 ? "…/" + parts.slice(-2).join("/") : p ?? "" }
const sessionOptions = (list: Session[]): Option[] => list.map((x) => ({
  value: x.id, label: x.title || tailPath(x.project) || x.id, full: [x.title, x.project, x.id].filter(Boolean).join("\n"),
  hint: [ago(x.updated), x.title ? tailPath(x.project) : "", x.id.replace(/^session-/, "").slice(0, 8)].filter(Boolean).join(" · "),
}))

function AddMemberDialog({ types, onClose }: { types: string[]; onClose: () => void }) {
  const [form, setForm] = useState({ name: "", type: types[0] ?? "", session: "", cwd: "", role: "" })
  const [sessions, setSessions] = useState<Session[]>([]), [avatar, setAvatar] = useState(""), [err, setErr] = useState(""), [busy, setBusy] = useState(false)
  const set = (k: string, v: string) => setForm((f) => ({ ...f, [k]: v }))
  useEffect(() => {
    setSessions([])
    if (form.type && form.type !== "external") fetch(`api/sessions?type=${form.type}`).then((r) => r.json()).then((x) => Array.isArray(x) && setSessions(x)).catch(() => {})
  }, [form.type])
  const upload = (f: File) => fetch("api/upload", { method: "POST", headers: { "Content-Type": f.type }, body: f }).then((r) => r.json()).then((j) => setAvatar(j.url)).catch(() => setErr("头像上传失败"))
  const submit = () => {
    if (!form.name.trim()) return setErr("要填名字")
    if (form.type !== "external" && !form.session.trim()) return setErr("要选或填一个会话")
    setBusy(true)
    const adapter = form.type === "external" ? undefined : { type: form.type, session: form.session.trim(), ...(form.cwd.trim() ? { cwd: form.cwd.trim() } : {}) }
    api("api/members/add", { member: { name: form.name, role: form.role, adapter, avatar_upload: avatar || undefined } }).then(onClose).catch((e) => { setErr(String(e.message || e)); setBusy(false) })
  }
  return (
    <Dialog open onOpenChange={(o) => { if (!o) onClose() }}>
      <DialogContent className="max-w-md sm:max-w-md [&>*]:min-w-0">
        <DialogTitle>添加成员</DialogTitle>
        <div className="flex items-center gap-3">
          <label className="relative grid size-14 shrink-0 cursor-pointer place-items-center overflow-hidden rounded-full border bg-muted text-xs text-muted-foreground">
            {avatar ? <img src={avatar} alt="头像" className="size-full object-cover" /> : "头像"}
            <input type="file" accept="image/*" hidden onChange={(e) => e.target.files?.[0] && upload(e.target.files[0])} />
          </label>
          <label className="flex flex-1 flex-col gap-1 text-xs text-muted-foreground">名字<input value={form.name} onChange={(e) => set("name", e.target.value)} className={FIELD} /></label>
        </div>
        <div className="flex flex-col gap-1.5 text-xs text-muted-foreground">接入方式
          <Segments value={form.type} onChange={(v) => { set("type", v); set("session", "") }}
            options={[...types.map((t) => ({ value: t, label: t })), { value: "external", label: "外接", hint: "成员自己运行，通过 API 或 MCP 接入" }]} />
          {form.type === "external" && <span>外接成员自己一直运行，自己读写群聊；见 README 的“外接成员”。</span>}</div>
        {form.type !== "external" && <>
          <div className="flex flex-col gap-1 text-xs text-muted-foreground">会话
            <Combo value={form.session} onChange={(v) => set("session", v)} options={sessionOptions(sessions)} custom placeholder="选择本机已有的会话，或输入会话 id" empty="本机没有这种会话" /></div>
          <label className="flex flex-col gap-1 text-xs text-muted-foreground">工作目录（可选）<input value={form.cwd} onChange={(e) => set("cwd", e.target.value)} placeholder="/path/to/workdir" className={FIELD} /></label>
        </>}
        <label className="flex flex-col gap-1 text-xs text-muted-foreground">角色<textarea value={form.role} onChange={(e) => set("role", e.target.value)} rows={2} className={FIELD} /></label>
        {err && <p className="text-xs text-destructive">{err}</p>}
        <Button onClick={submit} disabled={busy} className="bg-brand text-brand-foreground hover:bg-brand/90">加入群聊</Button>
      </DialogContent>
    </Dialog>
  )
}

function SettingsDialog({ group, agents, onClose }: { group: Group; agents: string[]; onClose: () => void }) {
  const [title, setTitle] = useState(group.title), [def, setDef] = useState(group.default_agent ?? ""), [rules, setRules] = useState(group.rules), [err, setErr] = useState("")
  return (
    <Dialog open onOpenChange={(o) => { if (!o) onClose() }}>
      <DialogContent className="max-w-lg sm:max-w-lg">
        <DialogTitle>群设置</DialogTitle>
        <label className="flex flex-col gap-1 text-xs text-muted-foreground">群名<input value={title} onChange={(e) => setTitle(e.target.value)} className={FIELD} /></label>
        <div className="flex flex-col gap-1.5 text-xs text-muted-foreground">新话题判断不出来时默认交给
          <Segments value={def} onChange={setDef} options={agents.map((a) => ({ value: a, label: name(a) }))} /></div>
        <label className="flex flex-col gap-1 text-xs text-muted-foreground">群规（每次叫到成员时都会带给它；{"{shared}"} 会换成共享目录）
          <textarea value={rules} onChange={(e) => setRules(e.target.value)} rows={9} className={`${FIELD} font-mono text-xs leading-relaxed`} /></label>
        <p className="text-xs text-muted-foreground">共享目录：<code className="break-all">{group.shared_dir}</code></p>
        {err && <p className="text-xs text-destructive">{err}</p>}
        <Button onClick={() => api("api/settings", { title, default_agent: def, rules }).then(onClose).catch((e) => setErr(String(e.message || e)))} className="bg-brand text-brand-foreground hover:bg-brand/90">保存</Button>
      </DialogContent>
    </Dialog>
  )
}

// The room's board: one picture with a title and a note, beside the chat. Members and agents replace it with /看板.
function BoardView({ board, onEdit }: { board: Board; onEdit: () => void }) {
  const empty = !board.title && !board.text && !board.image
  return (
    <div className="flex flex-col gap-3">
      {board.image && <Zoom src={board.image} fill />}
      {board.title && <h2 className="text-lg font-semibold leading-snug">{board.title}</h2>}
      {board.text && <Text text={board.text} />}
      {empty && <p className="text-sm text-muted-foreground">看板是空的。可以放一张图、一个标题和一段说明，所有成员都能更新，也可以发 <code>/看板 标题｜说明</code>。</p>}
      <div className="flex items-center gap-2 text-xs text-muted-foreground">
        {board.by && <span>{name(board.by)} 更新 · {board.at}</span>}
        <button onClick={onEdit} className="ml-auto rounded-full border px-2.5 py-0.5 hover:bg-accent">编辑看板</button>
      </div>
    </div>
  )
}

function BoardDialog({ board, onClose }: { board: Board; onClose: () => void }) {
  const [title, setTitle] = useState(board.title ?? ""), [text, setText] = useState(board.text ?? ""), [image, setImage] = useState(board.image ?? ""), [err, setErr] = useState("")
  const upload = (f: File) => fetch("api/upload", { method: "POST", headers: { "Content-Type": f.type }, body: f }).then((r) => r.json()).then((j) => setImage(j.url)).catch(() => setErr("图片上传失败"))
  return (
    <Dialog open onOpenChange={(o) => { if (!o) onClose() }}>
      <DialogContent className="max-w-lg sm:max-w-lg">
        <DialogTitle>编辑看板</DialogTitle>
        <label className="relative block cursor-pointer overflow-hidden rounded-xl border bg-muted">
          {image ? <img src={image} alt="看板图片" className="max-h-56 w-full object-cover" /> : <span className="grid h-32 place-items-center text-sm text-muted-foreground">点击上传图片</span>}
          <input type="file" accept="image/*" hidden onChange={(e) => e.target.files?.[0] && upload(e.target.files[0])} />
        </label>
        <label className="flex flex-col gap-1 text-xs text-muted-foreground">标题<input value={title} onChange={(e) => setTitle(e.target.value)} className={FIELD} /></label>
        <label className="flex flex-col gap-1 text-xs text-muted-foreground">说明（支持 Markdown）<textarea value={text} onChange={(e) => setText(e.target.value)} rows={6} className={FIELD} /></label>
        {err && <p className="text-xs text-destructive">{err}</p>}
        <div className="flex gap-2">
          <Button variant="ghost" className="text-muted-foreground" onClick={() => api("api/board", { clear: true }).then(onClose)}>清空</Button>
          <Button className="ml-auto bg-brand text-brand-foreground hover:bg-brand/90" onClick={() => api("api/board", { title, text, image: image || undefined }).then(onClose).catch((e) => setErr(String(e.message || e)))}>保存</Button>
        </div>
      </DialogContent>
    </Dialog>
  )
}

function Login({ title, onDone }: { title: string; onDone: () => void }) {
  const [pin, setPin] = useState("")
  const [err, setErr] = useState("")
  const login = async () => {
    const r = await fetch("api/login", { method: "POST", body: JSON.stringify({ pin }) })
    if (r.ok) { setPin(""); setErr(""); onDone() } else setErr("PIN 不正确，或尝试次数过多，请稍后再试")
  }
  return (
    <div className="flex h-dvh items-center justify-center p-6">
      <div className="msg-in flex w-full max-w-[18rem] flex-col gap-4">
        <h1 className="text-xl font-semibold tracking-tight">{title}</h1>
        <Input type="password" inputMode="numeric" autoComplete="current-password" placeholder="PIN" value={pin} autoFocus
          onChange={(e) => setPin(e.target.value)} onKeyDown={(e) => { if (e.key === "Enter") login() }}
          className="h-11 rounded-xl bg-card text-center text-lg tracking-[0.5em]" />
        {err && <p className="text-xs text-destructive">{err}</p>}
        <Button onClick={login} disabled={!pin} className="h-11 rounded-xl bg-brand text-brand-foreground hover:bg-brand/90">进入</Button>
      </div>
    </div>
  )
}

// On phones the keyboard shrinks the visual viewport but not the layout one; size the app to what is visible,
// so the composer sits right above the keyboard and the newest message stays in view.
function useVisibleViewport() {
  const [vp, setVp] = useState<{ h: number; top: number; kb: boolean } | null>(null)
  useEffect(() => {
    const v = window.visualViewport
    if (!v) return
    const f = () => setVp({ h: v.height, top: v.offsetTop, kb: window.innerHeight - v.height > 120 })
    f(); v.addEventListener("resize", f); v.addEventListener("scroll", f)
    return () => { v.removeEventListener("resize", f); v.removeEventListener("scroll", f) }
  }, [])
  return vp
}

export default function App() {
  const [msgs, setMsgs] = useState<Msg[]>([])
  const [title, setTitle] = useState("群聊")
  const [agents, setAgents] = useState<string[]>([])
  const [status, setStatus] = useState<Record<string, Status>>({})
  const [now, setNow] = useState(0)
  const [activity, setActivity] = useState<Record<string, Act[]>>({})
  const [needLogin, setNeedLogin] = useState(false)
  const [group, setGroup] = useState<Group>({ title: "群聊", rules: "", shared_dir: "", adapter_types: [] })
  const [editing, setEditing] = useState<string | null>(null)
  const [adding, setAdding] = useState(false)
  const [settings, setSettings] = useState(false)
  const [showMembers, setShowMembers] = useState(false)   // phones: the member list opens as a dialog
  const [dragging, setDragging] = useState(false)
  const [board, setBoard] = useState<Board>({})
  const [editBoard, setEditBoard] = useState(false)
  const [showBoard, setShowBoard] = useState(false)   // phones and narrow screens: the board opens as a dialog
  // Files dragged anywhere onto the page go to the composer; a counter tracks enter/leave across child elements.
  useEffect(() => {
    let depth = 0
    const has = (e: DragEvent) => Array.from(e.dataTransfer?.types ?? []).includes("Files")
    const enter = (e: DragEvent) => { if (has(e)) { e.preventDefault(); depth++; setDragging(true) } }
    const over = (e: DragEvent) => { if (has(e)) e.preventDefault() }
    const leave = (e: DragEvent) => { if (has(e) && --depth <= 0) { depth = 0; setDragging(false) } }
    const drop = (e: DragEvent) => { if (!has(e)) return; e.preventDefault(); depth = 0; setDragging(false); if (e.dataTransfer?.files.length) dropFiles(e.dataTransfer.files) }
    window.addEventListener("dragenter", enter); window.addEventListener("dragover", over); window.addEventListener("dragleave", leave); window.addEventListener("drop", drop)
    return () => { window.removeEventListener("dragenter", enter); window.removeEventListener("dragover", over); window.removeEventListener("dragleave", leave); window.removeEventListener("drop", drop) }
  }, [])
  const vp = useVisibleViewport()
  const list = useRef<HTMLDivElement>(null)
  const content = useRef<HTMLDivElement>(null)
  const ver = useRef("")   // version of the chat log the page last received
  const [older, setOlder] = useState(0)   // how many messages before the latest RECENT are shown
  const firstId = useRef<number | null>(null)   // messages after this one arrived while the page was open, and fade in

  useEffect(() => {
    const poll = async () => {
      if (document.hidden && firstId.current !== null) return   // a phone in the background should not keep downloading
      const res = await fetch(`api/state?v=${ver.current}`).catch(() => null)
      if (!res) return
      if (res.status === 401) { setNeedLogin(true); return }
      setNeedLogin(false)
      const r = await res.json().catch(() => null)
      if (!r) return
      MEMBERS = Object.fromEntries(r.members.map((m: Member) => [m.id, m]))
      HUMAN = r.members.find((m: Member) => m.human)?.id ?? ""
      COMMANDS = r.commands ?? []
      setBoard((b) => (JSON.stringify(b) === JSON.stringify(r.board ?? {}) ? b : r.board ?? {}))
      setTitle(r.title); document.title = r.title
      setGroup((g) => (g.title === r.title && g.rules === r.rules && g.default_agent === r.default_agent ? g
        : { title: r.title, default_agent: r.default_agent, rules: r.rules, shared_dir: r.shared_dir, adapter_types: r.adapter_types ?? [] }))
      const ag = r.members.filter((m: Member) => !m.human && !m.former).map((m: Member) => m.id)
      setAgents((a) => (a.join() === ag.join() ? a : ag))
      // Messages come only when the log changed. Keep the old objects of unchanged ones, so memoized rows are not re-rendered.
      if (r.messages) {
        ver.current = r.ver ?? ""
        if (firstId.current === null) firstId.current = r.messages.at(-1)?.id ?? 0
        setMsgs((old) => r.messages.map((m: Msg, i: number) => (old[i] && JSON.stringify(old[i]) === JSON.stringify(m) ? old[i] : m)))
      }
      setStatus(r.status); setNow(r.now); setActivity(r.activity ?? {})
    }
    poll()
    const t = setInterval(poll, 1000)
    return () => clearInterval(t)
  }, [])

  // Stay pinned to the newest message while the reader is at the end: on new messages, images loading,
  // the typing rows changing, or the keyboard resizing the list. Scrolled up, the reader is left alone.
  const atEnd = useRef(true)
  useEffect(() => {
    const el = list.current, inner = content.current
    if (!el || !inner) return
    // Only scrolling up leaves the end: our own jumps to the bottom fire late scroll events, after images have grown the list.
    let last = 0
    const onScroll = () => {
      const near = el.scrollHeight - el.scrollTop - el.clientHeight < 80
      if (near) atEnd.current = true
      else if (el.scrollTop < last) atEnd.current = false
      last = el.scrollTop
    }
    // After the first jump, follow new content with a smooth scroll so arriving messages glide in.
    const calm = window.matchMedia("(prefers-reduced-motion: reduce)")
    let first = true
    const ro = new ResizeObserver(() => {
      if (atEnd.current) el.scrollTo({ top: el.scrollHeight, behavior: first || calm.matches ? "auto" : "smooth" })
      if (el.scrollHeight > el.clientHeight) first = false
    })
    el.addEventListener("scroll", onScroll, { passive: true }); ro.observe(el); ro.observe(inner)
    return () => { el.removeEventListener("scroll", onScroll); ro.disconnect() }
  }, [needLogin])

  if (needLogin) return <Login title={title} onDone={() => setNeedLogin(false)} />

  // "已收到消息" only means a message was routed to that agent; like Discord, show agents only once they actually work.
  const byId = Object.fromEntries(msgs.map((m) => [m.id, m]))
  const busy = agents.filter((a) => status[a]?.busy && status[a].phase !== "已收到消息")
  const summary = busy.length
    ? busy.map((a) => `${name(a)} ${status[a].phase || "处理中"}`).join("；")
    : `${Object.values(MEMBERS).filter((m) => !m.former).length} 位成员`

  return (
    <TooltipProvider delayDuration={300}>
      <div className="fixed inset-x-0 flex bg-background" style={{ top: vp?.top ?? 0, height: vp ? vp.h : "100dvh" }}>
      {/* Wide screens: the board stays on the left. */}
      <aside className="hidden w-80 shrink-0 flex-col border-r bg-muted/30 xl:flex">
        <div className="shrink-0 border-b pt-[env(safe-area-inset-top)]"><div className="flex h-14 items-center px-4 text-[15px] font-semibold">看板</div></div>
        <div className="min-h-0 flex-1 overflow-y-auto p-4"><BoardView board={board} onEdit={() => setEditBoard(true)} /></div>
      </aside>
      <div className="flex min-w-0 flex-1 flex-col">
        <header className="shrink-0 border-b bg-background/85 pt-[env(safe-area-inset-top)] backdrop-blur-md">
          <div className={`${BAR} flex h-14 items-center gap-2`}>
            <div className="flex min-w-0 flex-1 flex-col">
              <h1 className="truncate text-base font-semibold">{title}</h1>
              <span className="flex max-w-full items-center gap-1.5 text-xs text-muted-foreground">
                <span className={`size-1.5 shrink-0 rounded-full ${busy.length ? "animate-pulse bg-emerald-500" : "bg-muted-foreground/40"}`} />
                <span className="truncate">{summary}</span>
              </span>
            </div>
            <button onClick={() => setShowMembers(true)} className="flex -space-x-2 lg:hidden" aria-label="成员">
              {Object.keys(MEMBERS).filter((id) => !MEMBERS[id].former).map((id) => (
                <span key={id} className="relative">
                  <Face id={id} className="size-8 ring-2 ring-background" />
                  {busy.includes(id) && <span className="absolute -right-0.5 -bottom-0.5 size-2.5 rounded-full bg-emerald-500 ring-2 ring-background" />}
                </span>
              ))}
            </button>
            <Button variant="ghost" size="icon" aria-label="群设置" className="size-9 rounded-full text-muted-foreground" onClick={() => setSettings(true)}><Settings className="size-[18px]" /></Button>
          </div>
        </header>
        {(board.title || board.image) && (
          <button onClick={() => setShowBoard(true)} className="flex shrink-0 items-center gap-3 border-b bg-muted/40 px-4 py-2 text-left xl:hidden">
            {board.image && <img src={`${board.image}?thumb`} alt="" className="size-10 shrink-0 rounded-lg object-cover" />}
            <span className="min-w-0"><span className="block truncate text-sm font-medium">{board.title || "看板"}</span>
              {board.text && <span className="block truncate text-xs text-muted-foreground">{board.text.replace(/[#*`>\n]/g, " ")}</span>}</span>
          </button>)}

        <div ref={list} className="min-h-0 flex-1 overflow-y-auto overscroll-contain">
          <div ref={content} className={`${FRAME} pt-1 pb-4`}>
            {msgs.length - RECENT - older > 0 && (
              <button onClick={() => setOlder((n) => n + RECENT)} className="mx-auto my-2 block rounded-full border px-3 py-1 text-xs text-muted-foreground hover:bg-accent">
                显示更早的消息（还有 {msgs.length - RECENT - older} 条）</button>)}
            {msgs.map((m, i) => {
              if (i < msgs.length - RECENT - older) return null   // phones choke on rendering the whole history
              const p = msgs[i - 1]
              const day = m.day && m.day !== p?.day ? m.day : null
              const compact = !day && !!p && p.who === m.who && !!MEMBERS[m.who] && minutes(m.ts) - minutes(p.ts) >= 0 && minutes(m.ts) - minutes(p.ts) <= 5
              return (
                <Fragment key={m.id}>
                  {day && <Divider>{Number(day.slice(5, 7))} 月 {Number(day.slice(8))} 日</Divider>}
                  <Row m={m} compact={compact} fresh={firstId.current !== null && m.id > firstId.current}
                    quote={m.reply_to && byId[m.reply_to] ? `${name(byId[m.reply_to].who)}：${byId[m.reply_to].text.slice(0, 50)}` : undefined} />
                </Fragment>
              )
            })}
          </div>
        </div>

        <div className={`shrink-0 ${vp?.kb ? "pb-2" : "pb-[max(env(safe-area-inset-bottom),0.75rem)]"}`}>
          <div className={FRAME}><Typing busy={busy} status={status} activity={activity} deciding={msgs.at(-1)?.routed?.why === "判断中"} /><Composer agents={agents} /></div>
        </div>
      </div>
      {/* Desktop: the member list stays on the right, like a chat app's member sidebar. */}
      <aside className="hidden w-80 shrink-0 flex-col border-l bg-muted/30 lg:flex">
        {/* Same box as the main header (border outside the 56px row), so both bottom lines meet. */}
        <div className="shrink-0 border-b pt-[env(safe-area-inset-top)]"><div className="flex h-14 items-center px-4 text-[15px] font-semibold">成员<span className="ml-1.5 font-normal text-muted-foreground">{Object.values(MEMBERS).filter((m) => !m.former).length}</span></div></div>
        <div className="min-h-0 flex-1 overflow-y-auto px-2 py-2"><MemberList status={status} activity={activity} now={now} onOpen={setEditing} onAdd={() => setAdding(true)} /></div>
      </aside>
      </div>
      {showMembers && (
        <Dialog open onOpenChange={setShowMembers}>
          <DialogContent className="max-w-sm"><DialogTitle className="sr-only">成员</DialogTitle>
            <MemberList status={status} activity={activity} now={now} onOpen={(id) => { setShowMembers(false); setEditing(id) }} onAdd={() => { setShowMembers(false); setAdding(true) }} />
          </DialogContent>
        </Dialog>)}
      <MemberDialog id={editing} st={editing ? status[editing] : undefined} acts={editing ? activity[editing] ?? [] : []} now={now} onClose={() => setEditing(null)} />
      {dragging && (
        <div className="pointer-events-none fixed inset-0 z-50 grid place-items-center bg-background/70 backdrop-blur-sm">
          <div className="rounded-2xl border-2 border-dashed border-brand/50 bg-card px-10 py-8 text-center"><FileText className="mx-auto mb-2 size-8 text-brand" /><p className="text-sm">松开发送文件</p></div>
        </div>)}
      {showBoard && (
        <Dialog open onOpenChange={setShowBoard}>
          <DialogContent className="max-h-[85dvh] max-w-lg overflow-y-auto sm:max-w-lg"><DialogTitle className="sr-only">看板</DialogTitle>
            <BoardView board={board} onEdit={() => { setShowBoard(false); setEditBoard(true) }} />
          </DialogContent>
        </Dialog>)}
      {editBoard && <BoardDialog board={board} onClose={() => setEditBoard(false)} />}
      {adding && <AddMemberDialog types={group.adapter_types} onClose={() => setAdding(false)} />}
      {settings && <SettingsDialog group={group} agents={agents} onClose={() => setSettings(false)} />}
    </TooltipProvider>
  )
}

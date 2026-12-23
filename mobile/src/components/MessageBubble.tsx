/**
 * One message row in a thread. Ported from the web's `MessageBubble`, restyled
 * native and with the touch affordances a phone needs.
 *
 * Layout mirrors the web: your messages align right with the filled accent,
 * everyone else's align left in a raised bubble. A soft-deleted message leaves a
 * muted "Message deleted" tombstone in its original spot, so the thread never
 * silently reshuffles.
 *
 * **Group sender attribution.** In a *group* thread an incoming message shows its
 * sender's avatar + name on a line above the bubble — without it, three people's
 * left-aligned bubbles are indistinguishable. Only the *first* bubble of a
 * consecutive run from one sender is labelled (`showSender`, decided by the
 * caller), so a burst reads as one block. Three deliberate exclusions, all
 * handled by the caller passing `showSender={false}`: 1:1 threads (only one
 * person it could be), your own messages (right-alignment already says they're
 * yours), and a run's later bubbles.
 *
 * **Long-press opens the action menu** (Phase 9b M1) — Copy/Edit/Delete on your
 * own, Copy/Report on someone else's, plus the quick-reaction row. This replaced
 * a long-press that went straight to a delete confirm: a gesture that only ever
 * deletes is a trap, and there was nowhere to put edit. The bubble measures its
 * own screen rect and hands it up, because the menu anchors itself under the
 * bubble you actually pressed (see `MessageActionMenu`). A deleted message's
 * tombstone has no menu — there's nothing left to act on.
 *
 * **Reaction pills** (Phase 9b M2) hang off the bubble's lower edge on its near
 * side, and tapping one opens "who reacted" — see `ReactionPills` for why that's
 * the only gesture on them. They sit *outside* `BubbleBody` on purpose: the menu
 * re-renders that component at the bubble's measured rect, and a pill overlapping
 * its edge with a negative margin would both alter the measurement and duplicate
 * the pills over the real ones.
 *
 * **Send state** (Phase 9b M4) shows on your own bubbles: a clock while the
 * message is still in the outbox, one tick once the server has it, two accented
 * ticks once everyone it was for has read it. A send that *failed* keeps its
 * place, dimmed, with Retry and Discard beneath — text someone typed is never
 * thrown away on their behalf. What "read" means lives in `src/readReceipts.ts`,
 * not here; this component only draws what it's handed.
 *
 * **Replies** (Phase 9b M3) add two things. A message with replies grows a
 * "3 replies" branch beneath it that opens the focused thread view, and a reply
 * is marked as belonging to a thread — **the strand edge** (M9g): one bar down
 * the bubble's outer side, accent on theirs, white-on-the-fill inside a 1px
 * ring on yours. **Tapping a bubble that wears one opens its strand.**
 *
 * The bar replaced a collapsed quote of the message being answered, drawn inside
 * every reply's bubble. The quote said more, and that was the problem: it
 * repeated the same two lines down every reply in a strand, cost two lines of
 * height on each, and still couldn't tell two side-conversations apart — it
 * names a message, never a conversation. **Inside a strand a reply is a plain
 * bubble** (`insideStrand`): everything in there belongs to the one thread, so a
 * mark saying so on each bubble would say nothing. `messaging.md` → *The strand
 * edge* has the full argument and what the bar deliberately doesn't say.
 *
 * **Run grouping and chat typography** (Phase 9b M5). A bubble knows whether it
 * ends a run (`endsRun`, decided by the caller, which is the only place that can
 * see the neighbours) and that drives two things: the timestamp, and the tighter
 * spacing that makes a burst read as one block. It drove a third — a squared-off
 * tail corner on the run's last bubble — until M9g, which gave every bubble the
 * same corner so the strand edge reads the same on all of them. The time itself
 * is now a **clock** ("14:32") rather than "5m ago" — the day separator above
 * carries the date, so what a bubble has to answer is when in the day. URLs and email addresses are **tappable**, and a message that
 * is nothing but one to three emoji drops its bubble and is drawn large.
 *
 * **Inline formatting** (Phase 9b M8). `*bold*`, `_italic_`, `~strikethrough~`
 * and `` `monospace` `` are drawn as what people meant by them rather than left
 * sitting there as stray punctuation — the markup people type out of habit, and
 * a message full of asterisks is what "this app doesn't know that" looks like.
 * The parse is render-time only: the stored text keeps its markup characters, so
 * an edit shows you what you typed and the body stays one blob under E2E.
 *
 * **Photos** (Phase 9b M7) sit above the caption inside the bubble, drawn at the
 * size the sender's phone recorded so the transcript doesn't reflow as they load,
 * and open full-screen on tap. A message may be a photo with no caption at all —
 * which is why the text is now rendered conditionally rather than always.
 *
 * **Select mode** (Phase 9b M8): a tap ticks the message and the row takes an
 * accent wash. It **wins over the strand edge's own tap** — while selecting, a
 * tap means exactly one thing everywhere on screen, so there's nothing to
 * mistake it for. The caller enforces that by withholding `onOpenThread` for as
 * long as a selection is on, which matters because an *unsent* message gets no
 * `onPress` even mid-selection (it has no server id to tick), and would
 * otherwise be the one bubble in a selection that opened a Modal instead.
 *
 * **One meaning per gesture**, the rule M2 settled: **long-press** = the action
 * menu (Reply included), **tap** = open the thread, on the bubbles that show a
 * strand edge and only those, **swipe right** = reply. A plain message's own tap
 * still does nothing. The rule is about ambiguity, not arithmetic — what it
 * forbids is one gesture meaning different things on different bubbles, which is
 * why a third gesture can be added without touching it.
 *
 * M9g revised the second half of that rule, which used to be "tap the branch"
 * with the bubble itself inert. What made it safe to widen is that the tap is
 * *earned by a visible mark*: a bubble is tappable exactly when it wears a bar,
 * it does one thing wherever it appears, and that thing only opens a view —
 * nothing is sent, changed or deleted by a mis-timed press, and closing the
 * strand puts you back where you were. The narrower version had the same
 * property on a smaller target (the quote block used to be the tap), so this is the
 * same gesture on a target big enough to hit. A tappable *link* inside the text
 * and **a photo** remain exceptions of the same kind, and long-pressing over any
 * of them still opens the menu.
 *
 * **Swipe right to reply** (`onSwipeReply`, wrapped by `SwipeToReply`) is the
 * third gesture, and it took two goes to get here. M3 shipped one and pulled it
 * after a day: a rightward drag on a bubble was also the navigator's
 * interactive back gesture, and the two raced for the touch — you'd swipe and
 * land on the conversation list with no reply started. The note left here said
 * the swipe could only return if the screen's back gesture went first, and
 * judged that too big a change. **That call was later reversed**: the thread
 * screen now disables its own back gesture (`app/_layout.tsx`), leaving one
 * owner for the drag, and back is the header's "← Back". The rule the file
 * header states is unbroken — this is a *third* gesture on the bubble, not a
 * second meaning for tap or hold. See `SwipeToReply` for the arming threshold
 * and why a scroll always wins.
 *
 * **Motion** (#395). A row rises in when it is new, a pill pops, the tick
 * cross-fades, an edit and a tombstone resolve in. The bubble only knows *how*;
 * whether a row is new is the caller's to say (`entering`), because a row
 * mounting is not a message arriving — `arrivals.ts` and `motion.ts` have the
 * rules, `messaging.md` → *What moves in the thread* has the reasons.
 */

import { useEffect, useMemo, useRef, useState } from 'react';
import * as Haptics from 'expo-haptics';
import {
  Animated,
  Linking,
  Pressable,
  StyleSheet,
  Text,
  type TextStyle,
  View,
} from 'react-native';

import { AuthedImage } from './AuthedImage';
import { Avatar } from './Avatar';
import { SendStateIcon } from './icons';
import { SettleIn } from './SettleIn';
import type { BubbleAnchor } from './MessageActionMenu';
import { SwipeToReply } from './SwipeToReply';
import { measureInWindow } from '@/measure';
import type { Mark } from '@/messageText';
import { bump, pop, rise, RISE_FROM, useEntrance, useReducedMotion } from '@/motion';
import { isEmojiOnly, parseMessageText } from '@/messageText';
import type { SendState } from '@/readReceipts';
import { colors, fonts, fontSize, radius, spacing } from '@/theme';
import type { Message, MessageAttachment, Reaction } from '@/types';
import { formatMessageTime } from '@/utils';

/**
 * The bubble itself — background, text, timestamp — with no positioning of its
 * own. Split out from `MessageBubble` so the action menu can redraw the pressed
 * bubble at its measured position and get *the real thing*, not a lookalike that
 * drifts the first time this styling changes. It deliberately carries no
 * `maxWidth`: the wrapper owns that, so a copy rendered into a fixed-width slot
 * fills it exactly.
 */
/**
 * Does this bubble wear the strand edge (M9g)? **The bar and the tap that opens
 * the strand both read this**, so a bubble is tappable exactly when it's marked.
 *
 * An emoji-only message is drawn without a bubble, so there'd be no edge to draw
 * on — but `large` already excludes replies for that reason, which is why this
 * doesn't need to ask.
 */
function wearsStrandEdge(message: Message, insideStrand: boolean) {
  return !!message.reply_to && !insideStrand;
}

export function BubbleBody({
  message,
  mine,
  status,
  settled = false,
  endsRun = true,
  insideStrand = false,
  mentionNames,
  onPhotoPress,
  onPhotoLongPress,
}: {
  message: Message;
  mine: boolean;
  /**
   * This bubble has just taken over from its own outbox entry (#395) — so its
   * tick is drawn changing *from* the clock. See `SendTick`.
   */
  settled?: boolean;
  /**
   * Drawn inside the focused strand rather than out in the transcript (M9g).
   * **Everything in a strand is part of that strand**, so a mark saying so on
   * every bubble would say nothing — in here they're plain bubbles, and the
   * only thing that names what you're answering is the composer's own label.
   * Defaults to false, so the transcript, the action menu's preview and any
   * bubble drawn on its own all agree.
   */
  insideStrand?: boolean;
  /**
   * Display names for the ids in `message.mentions` (Phase 9b M8), so an
   * `@Ada` in the text can be highlighted. Supplied by the screen, which is
   * where the participant list lives; omitted, the names still read fine as
   * ordinary words — the sender typed them into the message.
   */
  mentionNames?: Map<number, string>;
  /**
   * The send state to show beside the timestamp (Phase 9b M4). Only ever passed
   * for your own messages — a tick on someone else's would be meaningless — and
   * omitted entirely when receipts can't be shown, so the row of permanent
   * single ticks that would otherwise imply "nobody reads these" never appears.
   */
  status?: SendState;
  /**
   * Last bubble of a run (Phase 9b M5) — it carries the timestamp. Defaults to
   * true so a bubble drawn on its own (the action menu's preview, the focused
   * thread view) looks complete.
   */
  endsRun?: boolean;
  /**
   * Open a photo full-screen (Phase 9b M7). Omitted by the action menu's
   * preview, and by an in-flight bubble — there's nothing full-size to open
   * until the upload lands.
   */
  onPhotoPress?: (photo: MessageAttachment) => void;
  /**
   * Open the action menu from a press-and-hold over a photo (Phase 9b M7).
   * Separate from `onPhotoPress` because a photo is its own touch responder and
   * has to re-offer the gesture itself — see `MessagePhoto`.
   */
  onPhotoLongPress?: () => void;
}) {
  /**
   * The meta line goes on the run's last bubble only — that's the whole point of
   * grouping, and a timestamp repeated down five bubbles sent in one minute is
   * noise standing where the next message should be.
   *
   * **Two exceptions, and both are load-bearing rather than tidy-ups.** An
   * "Edited" marker is a disclosure: `messaging.md` calls it the thing that
   * makes editing safe at all, so it can't be suppressed by where a bubble
   * happens to sit in a run. And an unsent message has to show its clock or its
   * failure wherever it lands, or two queued messages would leave the first
   * looking sent.
   */
  const unsent = status === 'sending' || status === 'failed';
  const showMeta = endsRun || message.is_edited || unsent;
  /**
   * One to three emoji and nothing else: drop the bubble and draw it large, the
   * treatment every mainstream messenger gives it. A few lines of code and one
   * of the most-noticed details in a chat.
   *
   * Not for a reply, whose strand edge needs a bubble to sit on, and not for a
   * tombstone, which has no text of its own.
   */
  const photos = message.attachments ?? [];
  const large =
    !message.reply_to &&
    !message.is_deleted &&
    photos.length === 0 &&
    isEmojiOnly(message.text);

  /**
   * The strand edge (M9g) — a reply in the transcript wears one bar on its outer
   * side and nothing else. Inside a strand it wears nothing: see `insideStrand`.
   */
  const edged = wearsStrandEdge(message, insideStrand);

  /**
   * An edit resolves in rather than swapping (#395): the new words start faint
   * and come up to full strength. The same bubble instance sees both texts — an
   * edit is drawn on the tap by the pending layer and keeps its row's key — so
   * "the text changed" is knowable here without the screen saying so. Counted
   * rather than compared with the text at mount, so an edit refused back to the
   * original still reads as a change.
   *
   * A fade *in* of the new text, not a cross-fade with the old: the two are
   * different lengths and the bubble sizes to its words, so the old text would
   * have to re-wrap into the new bubble's width on its way out.
   */
  const [drawnText, setDrawnText] = useState(message.text);
  const [edits, setEdits] = useState(0);
  if (message.text !== drawnText) {
    setDrawnText(message.text);
    setEdits(edits + 1);
  }

  return (
    <View
      style={[
        large ? styles.bare : styles.bubble,
        !large && (mine ? styles.mine : styles.theirs),
        edged && (mine ? styles.strandMine : styles.strandTheirs),
      ]}
    >
      {/* Above the caption — the order a photo message reads in: the picture,
          then what you said about it. */}
      {photos.length > 0 ? (
        <View style={styles.photos}>
          {photos.map((photo) => (
            <MessagePhoto
              key={photo.id}
              photo={photo}
              onPress={onPhotoPress ? () => onPhotoPress(photo) : undefined}
              onLongPress={onPhotoLongPress}
            />
          ))}
        </View>
      ) : null}
      {message.text ? (
        <SettleIn key={edits} animate={edits > 0} opacity={[0.2, 1]}>
          <MessageText
            message={message}
            mine={mine}
            large={large}
            mentionNames={mentionNames}
          />
        </SettleIn>
      ) : null}
      {/* The meta line: time, the edited marker, then the tick. A row rather
          than one string because the tick is a glyph, and it has to sit on the
          text's baseline without the emoji-ish drift a font fallback gives. */}
      {showMeta ? (
        <View style={[styles.meta, large && styles.metaBare]}>
          <Text
            style={[
              styles.time,
              large ? styles.bareTime : mine ? styles.mineTime : styles.theirsTime,
            ]}
          >
            {formatMessageTime(message.created_at)}
            {/* An edit is disclosed, never silent: a thread is a shared record, and
                quietly changing what someone already read would make it worthless
                as one. */}
            {message.is_edited ? ' · Edited' : ''}
          </Text>
          {status && status !== 'failed' ? (
            <SendTick status={status} onSurface={!large} settled={settled} />
          ) : null}
        </View>
      ) : null}
    </View>
  );
}

/** What a bubble announces to a screen reader: the words, or "Photo" when
 * there aren't any (a photo with a caption reads as the caption — the photo is
 * announced by the image inside it). */
function describeMessage(message: Message) {
  if (message.text) return message.text;
  return (message.attachments ?? []).length > 0 ? 'Photo' : message.text;
}

/**
 * Longest edge of a photo inside a bubble.
 *
 * Bounded in *both* directions rather than just by width. A portrait phone photo
 * is 3:4, so width-only sizing gives it a bubble taller than the screen is wide
 * and pushes the rest of the conversation off the top — the height cap is what
 * keeps a tall photo from taking over the transcript. Tapping opens it properly.
 */
const PHOTO_WIDTH = 240;
const PHOTO_MAX_HEIGHT = 320;
const PHOTO_MIN_HEIGHT = 96;

/**
 * One photo in a bubble (Phase 9b M7).
 *
 * **The space is reserved before the image arrives**, computed from the
 * `width`/`height` the sender's phone recorded. That's the whole reason those
 * travel with the attachment: without them the row starts at zero height and
 * grows as each thumbnail loads, and a transcript that reflows while you're
 * reading it is the jankiest thing a chat can do — worse when you're scrolled
 * into history, because every load shoves the message you were reading.
 *
 * `AuthedImage`, not `Image`: media is behind `forward_auth` in production, so a
 * plain `<Image>` renders a blank box there while appearing to work in dev.
 */
function MessagePhoto({
  photo,
  onPress,
  onLongPress,
}: {
  photo: MessageAttachment;
  onPress?: () => void;
  /**
   * Opens the bubble's action menu. **Must be re-offered here rather than left
   * to the bubble**: this `Pressable` becomes the touch responder for anything
   * starting on the photo, so a press-and-hold never reaches the wrapper's
   * `onLongPress` at all. Without this the gesture fell through to `onPress` on
   * release and a long-press opened the lightbox — Reply and the rest were
   * unreachable from a photo.
   */
  onLongPress?: () => void;
}) {
  const ratio = photo.height > 0 ? photo.height / photo.width : 1;
  const height = Math.min(
    PHOTO_MAX_HEIGHT,
    Math.max(PHOTO_MIN_HEIGHT, Math.round(PHOTO_WIDTH * ratio))
  );

  return (
    <Pressable
      onPress={onPress}
      // A tap on a photo opening it is the one place the bubble's own "tap does
      // nothing" rule gives way, and it doesn't really break it: a photo is its
      // own target with its own obvious affordance, exactly like a link in the
      // text. Long-press keeps its meaning by being forwarded to the bubble's
      // menu — and passing `onLongPress` is also what stops `onPress` firing on
      // release, so the hold no longer opens the lightbox on the way out.
      onLongPress={onLongPress}
      // Matches the wrapper's, so the hold feels identical over a photo and over
      // the caption beside it.
      delayLongPress={350}
      accessibilityRole={onPress ? 'imagebutton' : 'image'}
      accessibilityLabel={onPress ? 'Photo, tap to open' : 'Photo'}
      accessibilityHint={
        onLongPress ? 'Press and hold for message actions' : undefined
      }
      style={{ width: PHOTO_WIDTH, height }}
    >
      <AuthedImage
        uri={photo.thumbnail}
        style={styles.photo}
        // `cover`: the bubble's slot is already the photo's aspect ratio unless
        // the height cap clipped it, and for the tall ones a filled crop reads
        // far better than a letterboxed strip. The full frame is a tap away.
        contentFit="cover"
        transition={120}
      />
    </Pressable>
  );
}

/**
 * What each emphasis mark looks like (Phase 9b M8).
 *
 * Kept beside the parser's vocabulary rather than inside it: `messageText.ts`
 * decides *what* a run is, this decides how it's drawn — the same split the
 * link segments already had.
 */
const MARK_STYLE: Record<Mark, TextStyle> = {
  bold: { fontWeight: '700' },
  italic: { fontStyle: 'italic' },
  strike: { textDecorationLine: 'line-through' },
  // Monospace also drops a hair in size, because at a shared point size a mono
  // face reads noticeably larger than the body text beside it.
  mono: { fontFamily: fonts.mono, fontSize: fontSize.base - 3 },
};

function markStyles(marks: Mark[] | undefined): TextStyle[] {
  return marks ? marks.map((mark) => MARK_STYLE[mark]) : [];
}

/**
 * A message's words: URLs and email addresses made tappable (Phase 9b M5), and
 * `*bold*` / `_italic_` / `~strikethrough~` / `` `monospace` `` drawn as what
 * people meant by them (Phase 9b M8).
 *
 * The cheapest "this feels broken" fixes in the whole phase — a link someone
 * sends was dead text you had to retype by hand, and the markup people type out
 * of habit sat there as literal asterisks. Splitting happens in
 * `messageText.ts`; this only decides what each run looks like and what a tap
 * does.
 *
 * 🔒 **Nothing is fetched, and nothing is rewritten.** Link *previews* are on
 * the phase's "not building" list — they'd mean the server retrieving every URL
 * anyone pastes, which is a tracking leak and an SSRF surface for a thumbnail.
 * And the markup is only ever *unrendered*, never stripped from the stored text:
 * the raw string is the source of truth, so an edit shows you exactly what you
 * typed and the body stays one opaque blob under E2E.
 */
function MessageText({
  message,
  mine,
  large,
  mentionNames,
}: {
  message: Message;
  mine: boolean;
  large: boolean;
  mentionNames?: Map<number, string>;
}) {
  const base = [
    large ? styles.largeEmoji : styles.text,
    !large && (mine ? styles.mineText : styles.theirsText),
  ];
  /**
   * Split once per message, not once per render.
   *
   * Ordinary text parses in microseconds, so this isn't about the common case —
   * it's about the worst one. The scan asks "does a run close here?" at each
   * delimiter it could open at, which is quadratic on a string full of openers
   * that never close (`*a *a *a …`). At the 5000-character message cap that's
   * tens of milliseconds, and a transcript re-renders on every poll, every
   * keystroke in the composer and every scroll — so an unmemoised parse turns
   * one awkward message into a permanently janky thread. Memoised, it's paid
   * once and the pathological case is bounded.
   *
   * The deps are all reference-stable: the text is immutable, `mentions` comes
   * from the query cache and `mentionNames` is memoised by the screen.
   */
  const segments = useMemo(() => {
    // 🔒 Resolved here, from names the *viewer* already has. The message carries
    // bare ids, so an id belonging to someone this viewer can't see resolves to
    // nothing and its `@Ada` simply renders as the words the sender typed —
    // which is the honest outcome, and the same rule an unresolvable reply quote
    // follows.
    const mentions = mentionNames
      ? (message.mentions ?? [])
          .map((id) => mentionNames.get(id))
          .filter((name): name is string => !!name)
      : [];
    return parseMessageText(message.text, { mentions });
  }, [message.text, message.mentions, mentionNames]);
  // The overwhelmingly common case: one unmarked run, one Text, no map.
  if (segments.length === 1 && segments[0].kind === 'text' && !segments[0].marks) {
    return <Text style={base}>{message.text}</Text>;
  }
  return (
    <Text style={base}>
      {segments.map((segment, index) =>
        segment.kind === 'link' ? (
          <Text
            // Position is a stable key here: the array is derived from an
            // immutable string, so the same text always splits the same way.
            key={`link-${index}`}
            style={[
              markStyles(segment.marks),
              mine ? styles.linkMine : styles.linkTheirs,
            ]}
            accessibilityRole="link"
            // Swallowed: a URL the OS has no handler for (a scheme nobody has
            // installed) rejects, and there is nothing useful to say about it
            // that the person tapping doesn't already know.
            onPress={() => Linking.openURL(segment.url).catch(() => {})}
          >
            {segment.text}
          </Text>
        ) : segment.kind === 'mention' ? (
          <Text
            key={`mention-${index}`}
            style={[
              markStyles(segment.marks),
              mine ? styles.mentionMine : styles.mentionTheirs,
            ]}
          >
            {segment.text}
          </Text>
        ) : (
          <Text key={`text-${index}`} style={markStyles(segment.marks)}>
            {segment.text}
          </Text>
        )
      )}
    </Text>
  );
}

/**
 * The tick (Phase 9b M4). Only one of the three states is worth noticing, so
 * only one is drawn at full strength: **read** goes to solid white against the
 * accent fill, while sending and sent sit at the same muted opacity as the
 * timestamp beside them. A tick that shouts on every message is a tick nobody
 * reads.
 *
 * It's always on your own bubble — which is always the accent fill, including
 * in the copy the action menu re-renders — so the colours need no near/far
 * pairing of their own.
 */
type TickState = Exclude<SendState, 'failed'>;

function SendTick({
  status,
  onSurface = true,
  settled = false,
}: {
  status: TickState;
  /**
   * False for an emoji-only message (Phase 9b M5), which has no accent fill
   * behind it — white-on-white would be an invisible tick, so it takes the
   * page's own ink colours instead.
   */
  onSurface?: boolean;
  /**
   * Mounted in place of an outbox bubble that showed the clock (#395).
   *
   * A send landing swaps a row keyed by a temp id for one keyed by the server's
   * (see `arrivals.ts`), so the clock and the tick are never the same component
   * and "the status changed" can't be seen from in here — the tick would simply
   * mount as a tick. This says what the glyph in this spot was a moment ago, so
   * clock → tick is drawn as the one change it is.
   */
  settled?: boolean;
}) {
  const strong = onSurface ? '#ffffff' : colors.accent;
  const muted = onSurface ? 'rgba(255,255,255,0.7)' : colors.inkFaint;
  const colourOf = (state: TickState) => (state === 'read' ? strong : muted);

  /**
   * Clock → tick → read tick as a cross-fade (#395): the outgoing glyph fades
   * out underneath while the new one resolves in over it.
   *
   * `leaving` is the glyph being replaced, kept in state so it's still there to
   * draw on the render that brings the new one. `null` means this spot has only
   * ever drawn one thing — an ordinary mount (a page of history, the action
   * menu's copy of the bubble), which doesn't animate. It is never cleared: at
   * rest it sits at opacity 0, and clearing it would be a render to remove
   * something invisible.
   */
  const [shown, setShown] = useState(status);
  const [leaving, setLeaving] = useState<TickState | null>(
    settled && status !== 'sending' ? 'sending' : null
  );
  if (status !== shown) {
    setLeaving(shown);
    setShown(status);
  }

  return (
    <View
      accessibilityRole="image"
      accessibilityLabel={
        status === 'sending' ? 'Sending' : status === 'read' ? 'Read' : 'Sent'
      }
      style={styles.tick}
    >
      {/* Both keyed on what's shown, so each change mounts a fresh pair that
          starts where it should — see `SettleIn`. */}
      {leaving ? (
        <SettleIn key={`from-${shown}`} animate opacity={[1, 0]} style={styles.tickLeaving}>
          <SendStateIcon state={leaving} color={colourOf(leaving)} size={13} />
        </SettleIn>
      ) : null}
      <SettleIn key={shown} animate={leaving !== null} scale={[0.6, 1]}>
        <SendStateIcon state={shown} color={colourOf(shown)} size={13} />
      </SettleIn>
    </View>
  );
}

/**
 * The emoji pills under a bubble.
 *
 * **One gesture: tap opens "who reacted".** The pill is a *display* of what the
 * thread said, so a tap goes to the detail of it rather than silently changing
 * it — and a tiny target that both toggles and, on a longer press, does something
 * else is exactly where a mis-timed press does the wrong thing.
 *
 * That leaves two unambiguous places to *change* your own reaction, which is one
 * more than the pill needed to be: the long-press menu's emoji row (tapping one
 * you've used takes it off) and the sheet this opens, where your own row reads
 * "Tap to remove". This deliberately differs from the feed's chips, which do
 * toggle on tap — a post has no long-press menu to carry the alternative.
 */
function ReactionPills({
  reactions,
  mine,
  onShowReactors,
}: {
  reactions: Reaction[];
  mine: boolean;
  onShowReactors?: () => void;
}) {
  /**
   * Which emoji were already here, so only a reaction that *arrives* pops
   * (#395) — not the pills a bubble mounts with, which would have every loaded
   * message's reactions popping at once on opening a thread and again on each
   * page of history.
   *
   * This is why the component stays mounted with nothing to draw: the bubble's
   * first reaction is the commonest arrival there is, and a component that only
   * mounted *with* it couldn't tell it from one that was always there. An emoji
   * that goes away is forgotten, so putting it back pops again; one that
   * arrives is never added, because a pill only asks at the moment it mounts.
   */
  const [settledEmoji, setSettledEmoji] = useState(
    () => new Set(reactions.map((reaction) => reaction.emoji))
  );
  const present = new Set(reactions.map((reaction) => reaction.emoji));
  if ([...settledEmoji].some((emoji) => !present.has(emoji))) {
    setSettledEmoji(
      new Set([...settledEmoji].filter((emoji) => present.has(emoji)))
    );
  }

  if (reactions.length === 0) return null;
  return (
    <View style={[styles.pillRow, mine ? styles.alignEnd : styles.alignStart]}>
      {reactions.map((reaction) => (
        <ReactionPill
          key={reaction.emoji}
          reaction={reaction}
          arriving={!settledEmoji.has(reaction.emoji)}
          onPress={onShowReactors}
        />
      ))}
    </View>
  );
}

function ReactionPill({
  reaction,
  arriving,
  onPress,
}: {
  reaction: Reaction;
  /** Not here when the bubble first drew — read once, as the pill mounts. */
  arriving: boolean;
  onPress?: () => void;
}) {
  const reduced = useReducedMotion();
  const appear = useEntrance(arriving, pop);

  // A count changing is the other thing a pill does — someone else adding the
  // same emoji, or yours coming off one that others share.
  const [nudge] = useState(() => new Animated.Value(1));
  const drawnCount = useRef(reaction.count);
  useEffect(() => {
    if (drawnCount.current === reaction.count) return;
    drawnCount.current = reaction.count;
    if (!reduced) bump(nudge);
  }, [reaction.count, reduced, nudge]);

  // Built once: a pill re-renders with its bubble on every poll, and an
  // interpolation is a node, not a number.
  const [moving] = useState(() => ({
    // Clamped: `pop` overshoots past 1 for the scale, and an opacity above 1
    // is at best ignored.
    opacity: appear
      ? appear.interpolate({
          inputRange: [0, 1],
          outputRange: [0, 1],
          extrapolate: 'clamp',
        })
      : 1,
    transform: [
      ...(appear
        ? [
            {
              scale: appear.interpolate({
                inputRange: [0, 1],
                outputRange: [0.6, 1],
              }),
            },
          ]
        : []),
      { scale: nudge },
    ],
  }));

  return (
    <Animated.View style={moving}>
      <Pressable
        onPress={onPress}
        hitSlop={4}
        accessibilityRole="button"
        accessibilityState={{ selected: reaction.reacted }}
        accessibilityLabel={`${reaction.emoji}, ${reaction.count}${
          reaction.reacted ? ', including you' : ''
        } — see who reacted`}
        style={({ pressed }) => [
          styles.pill,
          reaction.reacted && styles.pillMine,
          pressed && styles.pillPressed,
        ]}
      >
        <Text style={styles.pillEmoji}>{reaction.emoji}</Text>
        {/* A lone reaction needs no "1" beside it — the emoji is the whole
            message. The count only earns its space once it's ambiguous. */}
        {reaction.count > 1 ? (
          <Text style={styles.pillCount}>{reaction.count}</Text>
        ) : null}
      </Pressable>
    </Animated.View>
  );
}

export function MessageBubble({
  message,
  mine,
  showSender,
  endsRun = true,
  status,
  entering = false,
  settled = false,
  insideStrand = false,
  mentionNames,
  selected,
  onPress,
  onLongPress,
  onShowReactors,
  onOpenThread,
  onSwipeReply,
  onPhotoPress,
  onRetry,
  onDiscard,
}: {
  message: Message;
  mine: boolean;
  showSender: boolean;
  /**
   * Last bubble of a run from this sender (Phase 9b M5). Decided by the caller,
   * which is the only place that can see the neighbours — it drives the
   * timestamp and the tighter spacing that makes a burst read as one block.
   * Defaults true so a bubble drawn alone looks finished.
   */
  endsRun?: boolean;
  /** Its send state (Phase 9b M4) — your own messages only; see `BubbleBody`. */
  status?: SendState;
  /**
   * This message is new since the transcript first drew (#395), so the row
   * rises in instead of appearing. **Read once, as the row mounts** — and
   * decided by the caller, because mounting is not arriving: the first load, a
   * page of history and the server's copy of your own send all mount rows too.
   * `arrivals.ts` has the rule.
   */
  entering?: boolean;
  /** Just took over from its own outbox entry (#395); see `BubbleBody`. */
  settled?: boolean;
  /** Drawn inside the strand rather than the transcript; see `BubbleBody`. */
  insideStrand?: boolean;
  /** Names for this message's mention ids (Phase 9b M8); see `BubbleBody`. */
  mentionNames?: Map<number, string>;
  /** Ticked in select mode (Phase 9b M8) — the row takes an accent wash. */
  selected?: boolean;
  /**
   * What a plain tap does. **Only ever passed in select mode**, and it wins
   * over the strand edge's own tap below: while selecting, a tap means one
   * thing everywhere on the screen, which is why the rule can be suspended
   * without becoming ambiguous.
   */
  onPress?: () => void;
  /**
   * Opens the action menu, anchored to this bubble's rect on screen. Omitted
   * inside the focused thread view, which is deliberately menu-less — see
   * `MessageThreadView`. Also omitted while a message is still in the outbox:
   * every action on it (edit, delete, react, report) needs a server id it
   * hasn't got yet.
   */
  onLongPress?: (anchor: BubbleAnchor) => void;
  /** Open "who reacted" for this message — what tapping a pill does. */
  onShowReactors?: () => void;
  /** Open the focused thread view — what the reply-count affordance does. */
  onOpenThread?: () => void;
  /**
   * Start a reply — what a rightward swipe on the message does. Omitted is how
   * a message opts *out* of the gesture entirely (see `SwipeToReply`), which is
   * the caller's call: a read-only thread, a tombstone with nothing to answer,
   * a message still in the outbox, and select mode all withhold it. Same
   * destination as the menu's Reply, which stays the route for anyone who can't
   * make a drag.
   */
  onSwipeReply?: () => void;
  /** Open a photo full-screen (Phase 9b M7) — what tapping one does. */
  onPhotoPress?: (photo: MessageAttachment) => void;
  /** Send it again — offered under a `failed` bubble, with `onDiscard`. */
  onRetry?: () => void;
  /** Give up on a failed send and drop it. The only way text ever leaves. */
  onDiscard?: () => void;
}) {
  const bubbleRef = useRef<View>(null);
  const reactions = message.reactions ?? [];
  const replyCount = message.reply_count ?? 0;

  // The row's entrance (#395). Created at 0 rather than set to it, so the first
  // frame is already the start of the rise and not the finished row.
  const arrive = useEntrance(entering, rise);
  const [rising] = useState(() =>
    arrive
      ? {
          opacity: arrive,
          transform: [
            {
              translateY: arrive.interpolate({
                inputRange: [0, 1],
                outputRange: [mine ? RISE_FROM.mine : RISE_FROM.theirs, 0],
              }),
            },
          ],
        }
      : null
  );

  /**
   * A delete settles into its tombstone (#395) rather than the bubble blinking
   * out. Like an edit, it happens to a row that is already mounted — drawn on
   * the tap by the pending layer — so the flip is visible from here. Only that
   * flip animates: a tombstone that was one when the row mounted is history.
   *
   * The row's *height* still changes in one frame; see `motion.ts` for why
   * nothing in the transcript animates layout.
   */
  const [deletedOnMount] = useState(message.is_deleted);

  function handleLongPress() {
    if (!onLongPress) return;
    // A light tap under the finger is most of what makes the gesture feel
    // deliberate rather than accidental. Fire and forget — a phone without a
    // taptic engine simply resolves it.
    Haptics.impactAsync(Haptics.ImpactFeedbackStyle.Light).catch(() => {});
    // Measure first, open second: the menu positions itself from this rect, so
    // opening before it lands would put the menu somewhere and then move it.
    measureInWindow(bubbleRef.current, onLongPress);
  }

  /**
   * **Tapping a reply opens its strand** (M9g) — the tap the strand edge earns.
   *
   * This is the rule in the file header being revised rather than broken. The
   * bar is a visible affordance on the bubble, the tap does exactly one thing
   * wherever the bar appears, and what it does is open a view — nothing is sent,
   * changed or deleted, and closing the strand puts you back. That's the test a
   * gesture on a target this size has to pass, and "tap the quote", which this
   * replaces, passed it the same way on a smaller target.
   *
   * Only a *reply*. A root keeps its "3 replies" branch, so a bubble is tappable
   * **exactly when it wears a bar** — which is why this asks the same predicate
   * the bar does rather than restating it. Two spellings of "is this a reply in
   * the transcript" in two components is one prop away from a bubble that opens
   * a strand while showing nothing that says it would, and the invariant above
   * is the whole justification for widening the gesture. And `onPress` — select
   * mode — still wins.
   */
  const opensThread =
    !onPress && !!onOpenThread && wearsStrandEdge(message, insideStrand);

  return (
    // Tighter inside a run than between them (Phase 9b M5): the gap is what
    // tells you where one person's burst ends and the next begins, so it has to
    // mean something. Every bubble spaced equally is the shape the thread had
    // before, and it read as a wall.
    <Animated.View
      style={[
        styles.row,
        !endsRun && styles.rowInRun,
        // The wash is on the whole row, not the bubble: it has to read as "this
        // message is picked" rather than as a new kind of bubble, and it has to
        // be visible on a tombstone and behind reaction pills too.
        selected && styles.rowSelected,
        rising,
      ]}
    >
      {/* The whole message moves as one under a swipe — bubble, sender line,
          pills and the strand branch — because they are one message. Sliding
          the bubble out from under its own reactions would read as two things
          that had come apart. Withheld (`onSwipeReply` absent) is how a
          message declines the gesture; see the prop. */}
      <SwipeToReply onReply={onSwipeReply} testID={`swipe-to-reply-${message.id}`}>
        {showSender && (
          <View style={styles.senderLine}>
            <Avatar user={message.sender} size="xs" />
            <Text style={styles.senderName} numberOfLines={1}>
              {message.sender.display_name}
            </Text>
          </View>
        )}

        <View style={[styles.bubbleRow, mine ? styles.alignEnd : styles.alignStart]}>
          {message.is_deleted ? (
            <SettleIn
              animate={!deletedOnMount}
              scale={[0.92, 1]}
              style={styles.tombstone}
            >
              <Text style={styles.tombstoneText}>Message deleted</Text>
            </SettleIn>
          ) : (
            <Pressable
              ref={bubbleRef}
              onPress={onPress ?? (opensThread ? onOpenThread : undefined)}
              onLongPress={onLongPress ? handleLongPress : undefined}
              delayLongPress={350}
              // A bubble that opens something is a button and has to say so, or
              // the one affordance the bar promises is invisible to VoiceOver.
              accessibilityRole={opensThread ? 'button' : 'text'}
              accessibilityState={onPress ? { selected: !!selected } : undefined}
              // The label lets the menu be opened by assistive tech and driven in
              // tests, since a long-press isn't otherwise discoverable.
              // A photo with no caption would otherwise announce itself as an
              // empty message, which is how a screen reader reports "nothing here".
              accessibilityLabel={
                mine
                  ? `Your message: ${describeMessage(message)}`
                  : `Message from ${message.sender.display_name}: ${describeMessage(message)}`
              }
              // What the bar says, said out loud — the hint rather than the label,
              // so the message itself is still what's announced first and a bubble
              // stays findable by its words alone.
              //
              // 🔒 "part of a thread" and no more: the reply carries a bare id and
              // the root may be one this viewer was clipped out of, so naming it
              // here would hand over exactly what the payload withholds.
              accessibilityHint={
                opensThread
                  ? 'Part of a thread. Opens it. Press and hold for message actions'
                  : 'Press and hold for message actions'
              }
              style={[styles.bubbleWrap, status === 'failed' && styles.unsent]}
            >
              <BubbleBody
                message={message}
                mine={mine}
                status={status}
                settled={settled}
                endsRun={endsRun}
                insideStrand={insideStrand}
                mentionNames={mentionNames}
                onPhotoPress={onPhotoPress}
                // The same handler the wrapper uses, so the menu anchors to the
                // whole bubble either way — a menu that jumped to the photo's rect
                // when you happened to hold over the picture would read as a
                // different menu.
                onPhotoLongPress={onLongPress ? handleLongPress : undefined}
              />
            </Pressable>
          )}
        </View>

        {/* A failed send stays exactly where you left it, dimmed, with the two
            ways out beside the reason. **It is never dropped for you** — the text
            is something a person typed, and silently losing it is the one
            outcome this whole path exists to prevent. Discard is right there so
            "get rid of it" is still one tap, but it has to be your tap. */}
        {status === 'failed' ? (
          <View style={[styles.failedRow, styles.alignEnd]}>
            <Text style={styles.failedText}>Not sent</Text>
            <Pressable
              onPress={onRetry}
              hitSlop={8}
              accessibilityRole="button"
              accessibilityLabel="Try sending again"
            >
              <Text style={styles.failedAction}>Retry</Text>
            </Pressable>
            <Pressable
              onPress={onDiscard}
              hitSlop={8}
              accessibilityRole="button"
              accessibilityLabel="Discard this message"
            >
              <Text style={styles.failedDiscard}>Discard</Text>
            </Pressable>
          </View>
        ) : null}
        {/* Why, when the server said: some failures will only happen again. */}
        {status === 'failed' && message.outboxError ? (
          <Text style={styles.failedReason}>{message.outboxError}</Text>
        ) : null}

        {/* Rendered on a tombstone too. A reaction someone left is a thing that
            happened, and silently dropping it when the message is deleted would
            make it look as though they never did. */}
        {/* Always mounted, even with nothing to draw — it has to have been
            here *before* a first reaction to know that reaction is new. */}
        <ReactionPills
          reactions={reactions}
          mine={mine}
          onShowReactors={onShowReactors}
        />

        {/* The way into the focused thread from its **root** — a root wears no
            strand edge, so this is the only tap that opens one from here. (A reply
            is the other way in: since M9g the bubble's own tap does it.) Drawn as
            a branch off the bubble, the same living line the feed's comment
            threads use, so a thread reads as growing out of the message rather
            than as a button stuck under it. */}
        {replyCount > 0 && onOpenThread ? (
          <View style={mine ? styles.alignEnd : styles.alignStart}>
            <Pressable
              onPress={onOpenThread}
              hitSlop={6}
              accessibilityRole="button"
              accessibilityLabel={`${replyCount} ${
                replyCount === 1 ? 'reply' : 'replies'
              } — open thread`}
              style={({ pressed }) => [styles.threadLink, pressed && styles.pressed]}
            >
              <View style={styles.branch} />
              <Text style={styles.threadLinkText}>
                {replyCount} {replyCount === 1 ? 'reply' : 'replies'}
              </Text>
            </Pressable>
          </View>
        ) : null}
      </SwipeToReply>
    </Animated.View>
  );
}

const styles = StyleSheet.create({
  row: { marginBottom: spacing.sm },
  // Full-bleed by design: the row is inset by the list's padding, and a wash
  // that stopped at the bubble's edge would read as a selected *bubble* rather
  // than a selected message.
  rowSelected: { backgroundColor: colors.accentTint },
  // Inside a run. Not zero: the bubbles still need a hairline between them, and
  // at 2px they read as stacked rather than as one very tall message.
  rowInRun: { marginBottom: 2 },
  senderLine: {
    flexDirection: 'row',
    alignItems: 'center',
    gap: spacing.xs + 2,
    marginBottom: spacing.xs,
  },
  senderName: {
    flexShrink: 1,
    fontSize: fontSize.sm - 1,
    fontWeight: '500',
    color: colors.inkSoft,
  },
  bubbleRow: { flexDirection: 'row' },
  alignEnd: { justifyContent: 'flex-end' },
  alignStart: { justifyContent: 'flex-start' },
  bubbleWrap: { maxWidth: '80%' },
  bubble: {
    paddingHorizontal: spacing.md - 2,
    paddingVertical: spacing.sm,
    borderRadius: radius.lg,
  },
  mine: { backgroundColor: colors.accent },
  theirs: {
    backgroundColor: colors.raised,
    borderWidth: 1,
    borderColor: colors.line,
  },
  // ---- The strand edge (M9g) ----------------------------------------------
  // One bar on a reply's outer side, saying only that the message belongs to a
  // thread — not which one, and not whose. See `messaging.md` → *The strand
  // edge* for why that's the whole of it.
  //
  // **A border, not a bar drawn over the bubble.** The first cut absolutely
  // positioned a 3px strip and clipped it with `overflow: 'hidden'`; it read as
  // a blunt rectangle stuck on the side, because a clipped strip keeps its
  // square ends right up to where the corner cuts them off. A border follows the
  // radius and tapers into the curve, which is the whole difference between a
  // mark that belongs to the bubble and one sitting on top of it.
  //
  // The 3px comes back off the padding so the words sit exactly where they do in
  // a message that isn't a reply — a bubble mustn't reflow on becoming one.
  // Both sides are built the same way: **the bubble's own hairline moves outside
  // as an `outline`, and the bar becomes the border inside it.** Theirs would
  // otherwise have the accent bar *replacing* the hairline on that one side,
  // which reads as the bubble's edge changing colour rather than as a mark
  // sitting inside it. This is also what the web has always drawn, where the
  // hairline is a Tailwind `ring` (a box-shadow, outside the border box).
  strandTheirs: {
    borderWidth: 0,
    borderLeftWidth: 3,
    borderLeftColor: colors.accent,
    paddingLeft: spacing.md - 5,
    outlineWidth: 1,
    outlineColor: colors.line,
    outlineStyle: 'solid',
  },
  // White at full strength competes with the text on the fill; at 85% it reads
  // as a mark rather than a second highlight.
  strandMine: {
    borderRightWidth: 3,
    borderRightColor: 'rgba(255,255,255,0.85)',
    paddingRight: spacing.md - 5,
    // The ring the white bar ends against — white on the warm ground has no
    // outer edge of its own. `outline` (RN 0.76+) rather than a border because
    // it draws *outside* the box: a border would eat 1px of the fill on all four
    // sides and read as an outlined bubble instead of an edge to the bar.
    outlineWidth: 1,
    outlineColor: colors.accentDeep,
    outlineStyle: 'solid',
  },
  // No tail. M5 squared the near-bottom corner of a run's last bubble; M9g took
  // it out, because **every bubble having the same corner is what makes the
  // strand edge legible** — a bar running into a 6pt corner ends bluntly on some
  // bubbles and curves away on others, and the eye reads that difference as
  // meaning something when it doesn't. The run is still marked, by the spacing
  // and by the timestamp on its last bubble. It also settles a disagreement with
  // the web, which never drew a tail.
  // An emoji-only message has no bubble at all: the glyph is the message, and a
  // container around it would be a frame around a gesture.
  bare: { paddingVertical: spacing.xs },
  largeEmoji: { fontSize: 44, lineHeight: 52 },
  // A gap only when there's more than one photo — with a single one (all M7
  // sends today) this collapses to nothing and the caption below keeps its own
  // spacing.
  photos: { gap: spacing.xs, marginBottom: spacing.xs },
  photo: {
    width: '100%',
    height: '100%',
    // Slightly tighter than the bubble's own corner, so the photo sits *inside*
    // it rather than fighting the outline — the same relationship a rounded
    // image has to a rounded card everywhere else in the app.
    borderRadius: radius.md,
    backgroundColor: colors.line,
  },
  text: { fontSize: fontSize.base - 1, lineHeight: 21 },
  mineText: { color: '#ffffff' },
  theirsText: { color: colors.ink },
  // Underlined as well as tinted: on the accent fill a lighter shade of white
  // is not a strong enough signal on its own, and colour alone never is.
  linkMine: { color: '#ffffff', textDecorationLine: 'underline' },
  linkTheirs: { color: colors.accentDeep, textDecorationLine: 'underline' },
  // A mention is weighted rather than underlined (M8): it isn't tappable, and
  // an underline is this app's promise that something opens. Weight plus tint
  // is enough to find a name at a glance in a busy group, which is all a
  // mention has to do.
  mentionMine: { color: '#ffffff', fontWeight: '700' },
  mentionTheirs: { color: colors.accentDeep, fontWeight: '700' },
  meta: {
    marginTop: 2,
    flexDirection: 'row',
    alignItems: 'center',
    gap: spacing.xs,
  },
  // No bubble to sit inside, so the meta line aligns with the emoji above it.
  metaBare: { marginTop: 0 },
  bareTime: { color: colors.inkFaint },
  time: { fontSize: 11 },
  mineTime: { color: 'rgba(255,255,255,0.7)' },
  theirsTime: { color: colors.inkFaint },
  // Nudged down a hair: the glyph's optical centre sits above its box, so
  // aligning the boxes leaves the tick floating over the timestamp's baseline.
  tick: { marginTop: 1 },
  // The glyph being replaced, under the one replacing it. Out of flow, so the
  // spot is the width of the new glyph from the first frame.
  tickLeaving: { position: 'absolute', left: 0, top: 0 },
  // A send that hasn't landed is faded rather than restyled — it's the same
  // message, just not there yet, and a different colour would read as a
  // different kind of thing.
  unsent: { opacity: 0.55 },
  failedRow: {
    flexDirection: 'row',
    alignItems: 'center',
    gap: spacing.sm,
    marginTop: spacing.xs,
    paddingHorizontal: spacing.sm,
  },
  failedText: { fontSize: fontSize.sm - 1, color: colors.danger },
  failedAction: {
    fontSize: fontSize.sm - 1,
    fontWeight: '700',
    color: colors.accent,
  },
  failedReason: {
    fontSize: fontSize.sm - 1,
    color: colors.inkFaint,
    textAlign: 'right',
    paddingHorizontal: spacing.sm,
  },
  failedDiscard: { fontSize: fontSize.sm - 1, color: colors.inkFaint },
  // Pulled up over the bubble's lower edge, the standard chat treatment: the
  // pill reads as attached to that message rather than as a row of its own.
  pillRow: {
    flexDirection: 'row',
    flexWrap: 'wrap',
    gap: spacing.xs,
    marginTop: -spacing.sm,
    paddingHorizontal: spacing.sm,
  },
  pill: {
    flexDirection: 'row',
    alignItems: 'center',
    gap: 3,
    paddingHorizontal: spacing.sm - 2,
    paddingVertical: 2,
    borderRadius: radius.pill,
    backgroundColor: colors.raised,
    borderWidth: 1,
    borderColor: colors.lineStrong,
  },
  pillMine: { backgroundColor: colors.accentTint, borderColor: colors.accent },
  pillPressed: { opacity: 0.6 },
  // The branch into a reply thread: a short stub of line, then the count.
  threadLink: {
    flexDirection: 'row',
    alignItems: 'center',
    gap: spacing.xs,
    marginTop: spacing.xs,
    paddingHorizontal: spacing.sm,
    paddingVertical: 2,
  },
  branch: {
    width: 14,
    height: 1,
    backgroundColor: colors.lineStrong,
  },
  threadLinkText: {
    fontSize: fontSize.sm - 1,
    fontWeight: '600',
    color: colors.accent,
  },
  pressed: { opacity: 0.6 },
  pillEmoji: { fontSize: 13 },
  pillCount: { fontSize: fontSize.sm - 1, color: colors.inkSoft },
  tombstone: {
    maxWidth: '80%',
    paddingHorizontal: spacing.md - 2,
    paddingVertical: spacing.sm,
    borderRadius: radius.lg,
    backgroundColor: 'rgba(28,26,22,0.03)',
  },
  tombstoneText: {
    fontSize: fontSize.base - 1,
    fontStyle: 'italic',
    color: colors.inkFaint,
  },
});

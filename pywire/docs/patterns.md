# Messaging patterns: what pywire takes from ZeroMQ

A proposal, for Carl to decide on. Sources: libzmq 4.3.5's `doc/zmq_socket.txt`
and `doc/zmq_setsockopt.txt` (the source nixpkgs builds), RFC 28/REQREP and
29/PUBSUB at rfc.zeromq.org, and the zmqlab findings (Lillecarl/pyterm#1107).

## What ZeroMQ does when a peer is slow

Each socket type fixes one action for its "mute state", the state a peer's
queue is in at its high water mark:

| socket | routing out | mute state |
| --- | --- | --- |
| PUB, XPUB, RADIO | fan out | drop, silently |
| ROUTER | to a named peer | drop, silently (block or error with `ROUTER_MANDATORY`) |
| REP | back to the asker | drop, or error, if the asker is gone |
| PUSH, DEALER, REQ, CLIENT, SCATTER | round robin | block |
| PAIR, CHANNEL | the one peer | block |
| SERVER, PEER | to a named peer | error (`EAGAIN`, `EHOSTUNREACH`) |

So ZeroMQ ties the delivery policy to the routing shape. A fan-out cannot
block (until `XPUB_NODROP`), and a round robin cannot drop.

## The lessons

Each option that ZeroMQ added later marks a default that hurt someone:

| ZeroMQ default | the fix it added later | for pywire |
| --- | --- | --- |
| ROUTER drops a message to an unknown or full peer, silently | `ROUTER_MANDATORY` | a send to an unknown peer raises; a full peer blocks |
| XPUB drops at the bound, silently | `XPUB_NODROP` | nothing drops unless the channel's kind says it may, and every drop is counted |
| messages queue for a peer still connecting, and are lost if it never comes | `IMMEDIATE` | a session's outbox already holds them until a carrier comes or `linger` ends |
| REQ allows one request at a time, and a lost reply leaves it stuck | `REQ_RELAXED`, `REQ_CORRELATE`, then CLIENT/SERVER | a call carries an id; many calls run at once |
| the server learns of a new peer only from its first message | `PROBE_ROUTER` | a session server already hands out each session as it arrives |
| a subscriber that joins late misses what came before | `XPUB_WELCOME_MSG`, and the Guide's Clone pattern | a subscriber gets the current value when it joins |
| the second peer with an identity is refused | `ROUTER_HANDOVER` | a session that resumes already takes over from its old carrier |
| `CONFLATE` keeps only one single-frame message | — | a latest-wins channel is one kind of channel, per channel |

Three more come from zmqlab and from the drafts:

- **A reconnect loses and reorders messages** (zmqlab). pywire's session layer
  already numbers, acks and resends.
- **High water marks count messages, not bytes.** A 10 MB message counts as
  one. pywire's outbox counts bytes.
- **The draft types drop multipart messages and envelopes** (CLIENT, SERVER,
  RADIO, DISH). An envelope of identity frames is how ROUTER routes a reply,
  and it leaks into every application. pywire has a labelled lane per channel,
  and a session id per peer, so it needs no envelope.

## Delivery is the channel's kind, not the pattern's

Carl, 2026-12-14: what a slow peer causes depends on the kind of message, and
important messages block. So pywire splits ZeroMQ's socket type in two: the
**pattern** says who receives a message, and the **channel kind** says what a
full channel does. Any pattern carries any kind.

The kinds come from what pymux and pynixd send today, not from ZeroMQ's names:

| kind | a full channel | after a lost carrier | pymux today | pynixd today |
| --- | --- | --- | --- | --- |
| **ordered** | `send` blocks | resends from the peer's wanted number (built) | keys, paste, mouse, commands, clipboard, OSC events, file chunks, acks, the handshake | build dispatch, results, logs, path transfers |
| **keyed** | never blocks: a new value for a key replaces the unacked one | sends the newest value of each key the peer lacks (built) | `tree`, `watch`, sizes, focus, program status, modes, `forwards` (its `Told` class) | registration, telemetry samples |
| **lossy** | never blocks: the oldest unsent message drops, and the drop is counted | sends nothing again; the receiver counts what never came (built) | sound, `echo`, `behind` | — |

- **keyed generalizes `CONFLATE`.** ZeroMQ keeps one value per socket. pymux
  needs one value per key on one channel: a size per window, a focus per pane.
  pymux's `Told` replays every key on a new link because pymux has no resume.
  A pywire session resumes, so the peer still has what it acked, and the
  sender resends only the newest values it lacks. `remove(key)` is a value
  too: the peer gets None, and the outbox lets it go once acked.
- **lossy drops the oldest, not the newest.** For sound, the newest packet
  is the one worth playing. ZeroMQ's PUB drops the newest.
- **Frames are ordered, built late.** A mirror frame is a delta against the
  frame before it, so a sent frame must arrive. pymux builds it only when the
  writer gets to it, so a slow peer gets the newest screen. pywire gives an
  ordered channel `await channel.writable()`: it returns once every message
  sent so far is written to the lane (built). The lane's flow control, not
  the outbox, then paces the sender. This takes the place of pymux's queued
  "turns".

## The patterns

ZeroMQ needs a socket type per pattern because one socket shares one pipe per
peer. pywire has a session per peer and a cheap lane per channel. So most
patterns are a few lines over `Session.open`, and some are not needed at all.

| ZeroMQ | pywire | notes |
| --- | --- | --- |
| PAIR, CHANNEL | a channel | built |
| REQ/REP, DEALER/ROUTER, CLIENT/SERVER | **calls**: a request with an id, many in flight, each answered or failed (built: `pywire.rpc`) | no lockstep, no envelope; replaces pymux's ~30 hand-written ask/answer pairs (Lillecarl/pyterm#1100) |
| ROUTER's identities | sessions, by id | a send to an unknown session raises |
| PUB/SUB, XPUB/XSUB, RADIO/DISH | **topics**: a subscriber joins a topic, gets its current value, then each change (built: `pywire.topics`) | subscriptions travel to the publisher, as with XPUB; exact names, not byte prefixes; delivery by the topic's kind |
| PUSH/PULL, SCATTER/GATHER | **no pattern** | PUSH deals round robin and ignores load. pynixd picks a builder by score. Builders publish their capacity on a keyed topic, and the scheduler calls the one it picks |
| STREAM, PEER | none | edges carry raw transports; PEER is a session |

### Calls, as built

- **One ordered channel per call.** The channel's key is the call's id. The
  caller sends a `Request` (method and payload), and the server sends one
  answer: `Returned`, or `Failed` when the handler raised or has no such
  method. A shared channel with ids would put a large answer in front of
  every other call.
- **The caller's `End` before an answer cancels the call.** The server reads
  the channel while the handler runs, and cancels the handler at that `End`.
  A parked call, such as a worker's request for a job, so never takes a job
  for a caller that left. One answered just as the caller left is lost:
  closing that gap needs an ack of the answer, left for dispatch.
- **Three outcomes**: `CallFailed` (the handler raised), `NoSuchMethod`, and
  `SessionLost`, when the caller cannot know whether the handler ran.
- **Labels that start with `~` are pywire's own.** `Session.accept` never
  returns their channels, and `Session.open` refuses such a label. A pattern
  takes its channels with `Session.accept_reserved(label)`, which keeps them
  from the first one on, so a call that arrives before the server is ready
  waits for it. Topics use the same.
- A side that runs no `Calls.running` leaves a call to it waiting until the
  caller cancels it or the session is lost.
- **Each call in flight holds a lane.** Over HTTP/3 a carrier has 128
  streams at once (aioquic's default). More calls wait for a stream, and so
  does every new channel. 300 quick calls at once pass, but 128 parked calls,
  such as workers waiting for jobs, would hold every stream.

### Topics, as built

- **A subscription is one channel of the topic's kind**, labelled
  `~topic/<name>`. The subscriber opens it. The name is in the label, not in
  a first message, because a keyed or lossy outbox may replace or drop a
  first message.
- **A topic belongs to no session.** One `Topic`, `KeyedTopic` or
  `LossyTopic` serves every session that runs `Topics.running` with it. A
  subscriber that leaves or loses its session costs the others nothing.
  `topic.subscribers` counts the subscribers, and `wait(count)` waits for
  them, so a publisher can do work only while someone watches.
- **What a join gets, by kind:**
  - ordered: `Joined(snapshot)`, from a function the publisher gives, such
    as the log so far. Carl chose the snapshot over the last message. The
    publisher changes the state the snapshot reads, then calls `send`, with
    no await between. Each send takes a number before it waits, so a joiner
    gets each message once: in its snapshot, or as a message.
  - keyed: every key's value.
  - lossy: nothing from before the join.
- **A slow ordered subscriber is cut.** A send waits for every full
  subscriber at once, up to `cut_after` seconds, then cuts the ones still
  full. A cut subscriber reads what it has, then rejoins on its own and reads
  a new `Joined`. It so misses nothing, and the gap is marked.
- **A message over a subscriber's message limit fails the send**, and
  nothing is sent to anyone.
- **A subscription to a name the peer does not publish waits**, as does one
  of another kind.
- **Each subscription holds a lane for its whole life.** Over HTTP/3 that
  is one of 128 streams (Lillecarl/pyterm#1129).

## Decided, 2026-12-14

1. **A slow subscriber on an ordered topic is cut.** Each subscriber has its
   own outbox. The publisher waits for a full one only up to a bound; then
   that subscriber is cut, and it rejoins with the topic's current value. A
   stuck viewer so never stalls the others, as it does in pynixd's log
   fan-out today. ZeroMQ's guide does the same ("Suicidal Snail").
2. **Lossy is a kind**: ordered, keyed and lossy.
3. **Work dispatch, both ways.** Workers publish their capacity on a keyed
   topic and the application picks one and calls it. A round-robin helper,
   which skips full workers, sits on top for simple pools.

   Carl, later the same day: pynixd will likely move to work stealing, which
   he expects to be more efficient and to allow more complex graphs of
   builders. Then a worker pulls: it asks for work when it has room, as in
   the Guide's load-balancing broker, where a worker says READY first. Over
   pywire that is a call the worker makes, answered when a job is there, so
   many calls in flight matter more than the push helper. A node in a graph
   of builders both pulls from the node above and serves the nodes below.
   Dispatch is built last, so this is settled then.
4. **A call whose session is lost fails** with `SessionLost`, and the caller
   decides. pywire never runs a call twice.

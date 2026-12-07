// SWBAI 0.3 example bot (Node.js): face first, otherwise play the most
// expensive card it can (including enhance/accelerate/crystallize modes),
// otherwise end the turn. Supports persistent multi-game sessions.
import { createInterface } from 'node:readline';

function choose({ options, view, phase, seat }) {
  if (phase === 'mulligan') {
    const replace = view.hand.flatMap((card) => (card.cost > 3 ? [card.slot] : []));
    return options.find((o) => JSON.stringify(o.replace) === JSON.stringify(replace)) ?? options[0];
  }
  if (phase === 'awaiting_choice') {
    return options.find((o) => o.target?.zone === 'leader' && o.target.seat !== seat) ?? options[0];
  }
  const cost = (o) => o.mode_cost ?? view.hand[o.source.slot]?.cost ?? 0;
  const plays = options.filter((o) => o.kind === 'play_card').sort((a, b) => cost(b) - cost(a));
  return options.find((o) => o.kind === 'attack' && o.target.zone === 'leader')
    ?? plays[0]
    ?? options.find((o) => o.kind === 'attack')
    ?? options.find((o) => o.kind === 'end_turn')
    ?? options[0];
}

const input = createInterface({ input: process.stdin, crlfDelay: Infinity });
let matchId;
let seat;
for await (const line of input) {
  const message = JSON.parse(line);
  if (message.type === 'hello') {
    if (message.protocol !== 'swbai' || message.version !== '0.3' || message.profile !== 'constructed-closed-v3') {
      throw new Error('Unsupported protocol or profile');
    }
    const ready = { type: 'ready', version: message.version, profile: message.profile };
    if (message.format !== undefined) ready.format = message.format;
    console.log(JSON.stringify(ready));
  } else if (message.type === 'start_game') {
    matchId = message.match_id;
    seat = message.seat;
  } else if (message.type === 'request_action') {
    const option = choose({ ...message, seat });
    console.log(JSON.stringify({ type: 'action', match_id: matchId, request_id: message.request_id, option_id: option.id }));
  } else if (message.type === 'shutdown') {
    input.close();
    break;
  }
}

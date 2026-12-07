// SWBAI 0.2 example bot (Node.js): face first, otherwise play the most
// expensive card it can, otherwise end the turn.
import { createInterface } from 'node:readline';

function choose({ options, view, phase }) {
  if (phase === 'mulligan') {
    const replace = view.hand.flatMap((card) => (card.cost > 3 ? [card.slot] : []));
    return options.find((o) => JSON.stringify(o.replace) === JSON.stringify(replace)) ?? options[0];
  }
  if (phase === 'awaiting_choice') {
    return options.find((o) => o.target?.zone === 'leader' && o.target.seat !== view.self) ?? options[0];
  }
  const cost = (o) => view.hand[o.source.slot]?.cost ?? 0;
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
    if (message.protocol !== 'swbai' || message.version !== '0.2' || message.profile !== 'constructed-closed-v2') {
      throw new Error('Unsupported protocol or profile');
    }
    console.log(JSON.stringify({ type: 'ready', version: message.version, profile: message.profile }));
  } else if (message.type === 'start_game') {
    matchId = message.match_id;
    seat = message.seat;
  } else if (message.type === 'request_action') {
    const option = choose({ ...message, view: { ...message.view, self: seat } });
    console.log(JSON.stringify({ type: 'action', match_id: matchId, request_id: message.request_id, option_id: option.id }));
  } else if (message.type === 'end_game') {
    input.close();
    break;
  }
}

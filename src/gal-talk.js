// Tap a gal standing in the house (where her resident just finished a chore) or resting in her
// room, and she says a line in her own voice. The iOS app keeps the same table (GalTalk.swift).
import { galVoice, sfx } from './sfx.js';

export const TALK = {
  heisei: {
    meal_eating: ['もぐもぐタイム〜！チョーうまいし', 'ごはんおいしすぎてテンアゲ↑↑'],
    meal_finished: ['おなかパンパン〜！満腹あげぽよ↑↑', 'ごちそうさま〜！ちょべりぐ'],
    garbage: ['ゴミ出しかんりょ〜！外の空気うまっ', 'ゴミ捨てたし、心もスッキリだし'],
    dryer: ['ドライヤーおわり〜！髪チョーいい感じ', 'ドライヤー後のうちら最強だし'],
    laundry: ['洗濯物ゆらゆら〜いい天気じゃん', '干したての匂いチョー好き〜'],
    room: ['ひと休み中〜！ゴロゴロ最高だし', 'がんばったからゴロゴロタイム〜↑↑'],
  },
  reiwa: {
    meal_eating: ['いま食べてる。ごはん優勝', 'これうますぎてえぐい'],
    meal_finished: ['満腹。しあわせしか勝たん', 'ごちそうさま、ありよりのあり'],
    garbage: ['ゴミ出しおわり。玄関きれいすぎ', '外出たついでに深呼吸してた'],
    dryer: ['髪ツヤツヤ。ビジュ完成', 'ドライヤーおわり。サラサラえぐい'],
    laundry: ['洗濯物干した。空がエモい', 'いい匂い。柔軟剤しか勝たん'],
    room: ['部屋でチル中', 'ちょっと休憩中〜。ゆるっといこ'],
  },
  kuro: {
    meal_eating: ['うまっ！食べると元気出るね', 'ちゃんと食べるの大事っしょ'],
    meal_finished: ['おなかいっぱい！エネルギー満タン', 'ごちそうさま！次もがんばろ'],
    garbage: ['ゴミ出し完了！スッキリでアガる', '外の風きもちいい〜'],
    dryer: ['髪かわいたよ！気分もアガった', '自分の機嫌、バッチリとれた'],
    laundry: ['洗濯物ばっちり干した！', 'お日さまパワーで乾かすよ〜'],
    room: ['休むのも大事っしょ', 'ひと休みしたら、またいこ'],
  },
  hime: {
    meal_eating: ['もぐもぐ中♡おいしすぎ', '姫のごはんタイムだよ♡'],
    meal_finished: ['おなかいっぱい♡しあわせ〜', 'ごちそうさまでした♡'],
    garbage: ['ゴミ出しできたよ♡えらい？', 'お外きらきら♡'],
    dryer: ['髪つやつやで今日も姫♡', 'ふわふわ姫ヘア完成♡'],
    laundry: ['お洋服いい匂い♡', '洗濯物、風にゆれてかわちい♡'],
    room: ['お部屋でまったり♡', 'ちょっとおやすみ中…♡'],
  },
};

// Which lines fit: the chore she just did (meal has eating / finished), or resting in her room.
export const talkKey = (activity, inRoom = false) =>
  inRoom ? 'room' : activity.chore === 'meal' ? (activity.phase === 'finished' ? 'meal_finished' : 'meal_eating') : activity.chore;

// A line for this gal and place; not the same one twice in a row.
export function pickLine(gal, key, last, rng = Math.random) {
  const lines = (TALK[gal] || TALK.reiwa)[key] || [];
  const choices = lines.length > 1 ? lines.filter(line => line !== last) : lines;
  return choices[Math.floor(rng() * choices.length)] || '';
}

const said = new WeakMap();
function talk(figure) {
  const line = pickLine(figure.dataset.gal, figure.dataset.talk, said.get(figure));
  if (!line) return;
  said.set(figure, line);
  // One bubble at a time: another gal stops talking when this one starts.
  document.querySelectorAll('.gal-talk').forEach(b => { b.parentElement?.classList.remove('is-talking'); b.remove(); });
  const bubble = document.createElement('p'); bubble.className = 'gal-talk'; bubble.textContent = line;
  bubble.addEventListener('animationend', () => { bubble.remove(); figure.classList.remove('is-talking'); });
  figure.classList.add('is-talking');
  figure.append(bubble);
  // Keep the bubble on screen (the diners sit near the edges).
  // Measured without the pop-in scale: the bubble is centered on her.
  const at = figure.getBoundingClientRect(), half = bubble.offsetWidth / 2, center = at.left + at.width / 2, edge = 8;
  const nudge = Math.max(0, edge - (center - half)) - Math.max(0, center + half - (innerWidth - edge));
  if (nudge) bubble.style.setProperty('--nudge', nudge + 'px');
  sfx.pop();
  setTimeout(() => galVoice(figure.dataset.gal, line), 150);
}

// One listener for every gal, before the chore button she may stand in (the meal seats) gets the tap.
export function setupGalTalk() {
  document.addEventListener('click', (e) => {
    const figure = e.target.closest?.('[data-talk]');
    if (!figure) return;
    e.stopPropagation(); e.preventDefault();
    talk(figure);
  }, true);
  document.addEventListener('keydown', (e) => {
    const figure = e.target.closest?.('[data-talk]');
    if (!figure || (e.key !== 'Enter' && e.key !== ' ')) return;
    e.stopPropagation(); e.preventDefault();
    talk(figure);
  }, true);
}

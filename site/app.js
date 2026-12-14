'use strict';

const { cards, topics, metadata, wikiTopics } = window.wikiData;
const legacySections = [
  ['setups', 'Сборки и настройки'],
  ['benchmarks', 'Тесты и замеры'],
  ['purchases', 'Покупки'],
  ['cases', 'Практика'],
];
const wikiSections = wikiTopics?.map(name => [`topic:${name}`, name]);
function sectionOf(card) {
  if (!wikiSections) return card.category;
  return card.wikiTopic ? `topic:${card.wikiTopic}` : 'unassigned';
}

if (wikiSections && cards.some(card => !card.wikiTopic)) {
  wikiSections.push(['unassigned', 'Без темы']);
}
const catalog = [['all', 'Все карточки'], ...(wikiSections ?? legacySections)];
const sectionNames = new Map(catalog);
const topicNames = new Map(topics.map(topic => [topic.id, topic.name]));
const categoryCounts = new Map(catalog.map(([id]) => [id, 0]));
categoryCounts.set('all', cards.length);
for (const card of cards) {
  const section = sectionOf(card);
  categoryCounts.set(section, (categoryCounts.get(section) ?? 0) + 1);
}
const number = new Intl.NumberFormat('ru');
const search = document.querySelector('#search');
const topicFilter = document.querySelector('#topic-filter');
const entries = document.querySelector('#cards');
const results = document.querySelector('#results');
const empty = document.querySelector('#empty');
const clear = document.querySelector('#clear');
const categoryNav = document.querySelector('#categories');
let category = 'all';

function element(tag, classes, content) {
  const node = document.createElement(tag);
  if (classes) node.className = classes;
  if (content !== undefined && content !== null) node.textContent = content;
  return node;
}

function externalLink(url, label, classes) {
  const node = element('a', classes, label);
  node.href = url;
  node.target = '_blank';
  node.rel = 'noopener noreferrer';
  return node;
}

function telegram(id) {
  return `${metadata.permalink}/${id}`;
}

function searchWords(value) {
  return value.toLocaleLowerCase('ru').replaceAll('ё', 'е').match(/[\p{L}\p{N}]+/gu) || [];
}

function amount(value, forms) {
  const tail = value % 10;
  const lastTwo = value % 100;
  const form = lastTwo >= 11 && lastTwo <= 14 ? forms[2] : tail === 1 ? forms[0] :
    tail >= 2 && tail <= 4 ? forms[1] : forms[2];
  return `${number.format(value)} ${form}`;
}

function showLibrary() {
  const section = document.querySelector('#library');
  section.scrollIntoView();
}

const indexed = cards.map(card => ({
  card,
  words: searchWords([
    card.title, card.lead, card.author, card.date, card.status, card.tags.join(' '),
    card.wikiTopic,
    card.topics.map(id => topicNames.get(id)).join(' '),
    card.fields.map(field => [field.label, field.text].join(' ')).join(' '),
    card.sources.map(source => [source.id, source.label, source.author].join(' ')).join(' '),
    card.metric?.join(' '),
  ].join(' ')),
}));

const ordered = [];
const queues = new Map(catalog.slice(1).map(([id]) => [id, []]));
for (const entry of indexed) {
  queues.get(sectionOf(entry.card))?.push(entry);
}
const maxSectionCount = Math.max(0, ...Array.from(queues.values(), queue => queue.length));
for (let index = 0; index < maxSectionCount; index++) {
  for (const queue of queues.values()) {
    if (queue[index]) ordered.push(queue[index]);
  }
}

function renderStats() {
  const stats = document.querySelector('#archive-stats');
  const live = metadata.format?.startsWith('Telegram ');
  const items = [
    [live ? 'Загружено сообщений' : 'Сообщений в экспорте', number.format(metadata.messageCount)],
    ['Топиков в архиве', number.format(metadata.topicCount)],
    ['Карточек в каталоге', number.format(cards.length)],
    ['Период истории', metadata.periodShort],
  ];
  for (const [label, value] of items) {
    const item = element('div', 'stat');
    item.append(element('dt', '', label), element('dd', '', value));
    stats.append(item);
  }

  const origin = live ? metadata.format : metadata.format === 'HTML' ? `${metadata.pages} стр. HTML` : 'экспорт JSON';
  const portion = metadata.model ?
    `Модель ${metadata.model} обработала ${metadata.processedChunks} из ${metadata.chunkCount} порций текста.` : '';
  const windowNote = metadata.windowLimited ? 'Загружено окно последних сообщений.' : '';
  document.querySelector('#method-coverage').textContent = metadata.editorialCoverage ??
    `${origin} · ${metadata.period}. ${windowNote} ${portion} ${number.format(metadata.unassignedCount)} сообщений относятся к общей истории или не имеют надёжной привязки к теме. ID источников сверены с исходной историей.`;
  const note = document.querySelector('#sample-note');
  if (note && (metadata.processedChunks < metadata.chunkCount || metadata.selectionTopic != null)) {
    const topic = metadata.selectionTopic == null ? '' : ` · ${topicNames.get(metadata.selectionTopic)}`;
    note.textContent = `Выборка из архива${topic}. ${portion}`;
    note.hidden = false;
  }
}

function renderNavigation() {
  const directory = document.querySelector('#topic-directory');
  const chart = document.querySelector('#section-counts');
  for (const [id, label] of catalog) {
    const button = element('button', 'category', label);
    button.type = 'button';
    button.dataset.value = id;
    button.append(element('small', '', categoryCounts.get(id)));
    button.addEventListener('click', () => {
      category = id;
      render();
    });
    categoryNav.append(button);
    if (chart && id !== 'all') {
      const row = element('div', 'chart-row');
      const jump = element('button', 'text-button', label);
      jump.type = 'button';
      jump.addEventListener('click', () => {
        category = id;
        search.value = '';
        topicFilter.value = '';
        render();
        showLibrary();
      });
      const meter = element('meter');
      meter.min = 0;
      meter.max = Math.max(1, maxSectionCount);
      meter.value = categoryCounts.get(id);
      meter.setAttribute('aria-label', label);
      row.append(jump, meter, element('strong', '', meter.value));
      chart.append(row);
    }
  }

  for (const topic of topics) {
    const option = element('option', '', topic.name);
    option.value = topic.id;
    topicFilter.append(option);

    const row = element('article', 'topic-row');
    const cardCount = cards.filter(card => card.topics.includes(topic.id)).length;
    const count = amount(topic.count, ['сообщение', 'сообщения', 'сообщений']);
    row.append(element('strong', '', topic.name));
    const stat = element('p', '', count);
    if (cardCount) {
      const button = element('button', 'topic-button', amount(cardCount, ['карточка', 'карточки', 'карточек']));
      button.type = 'button';
      button.setAttribute('aria-label', `${button.textContent} по теме «${topic.name}»`);
      button.addEventListener('click', () => {
        category = 'all';
        search.value = '';
        topicFilter.value = topic.id;
        render();
        showLibrary();
      });
      stat.append(' · ', button);
    }
    row.append(stat);
    if (topic.hasLink || !topic.id) {
      const label = topic.id ? 'Тема ↗' : 'Группа ↗';
      row.append(externalLink(telegram(topic.id || metadata.guide), label, 'quiet-link'));
    }
    directory.append(row);
  }
}

function renderCard(card) {
  const node = element('article', 'card');
  node.id = card.id;
  const head = element('div', 'card-head');
  const kicker = element('p', 'card-kicker', sectionNames.get(sectionOf(card)));
  if (card.status) kicker.append(element('span', 'card-status', `· ${card.status}`));
  const title = element('h3');
  const anchor = element('a', '', card.title);
  anchor.href = '#' + card.id;
  title.append(anchor);
  const meta = [card.author, card.date, topicNames.get(card.topic)].filter(Boolean).join(' · ');
  head.append(kicker, title, element('p', 'card-meta', meta), element('p', 'card-lead', card.lead));

  const tags = element('div', 'tag-list');
  for (const tag of card.tags) {
    const button = element('button', 'tag', tag);
    button.type = 'button';
    button.setAttribute('aria-label', `Найти по тегу «${tag}»`);
    button.addEventListener('click', () => {
      search.value = tag;
      category = 'all';
      topicFilter.value = '';
      render();
      showLibrary();
      search.focus({ preventScroll: true });
    });
    tags.append(button);
  }
  head.append(tags);
  node.append(head);

  if (card.metric) {
    const metric = element('div', 'metric');
    metric.append(element('strong', '', card.metric[0]), element('span', '', card.metric[1]));
    node.append(metric);
  }

  const details = element('details');
  const summary = element('summary', '', 'Подробнее и источники');
  const content = element('div', 'detail-content');
  const facts = element('dl');
  for (const field of card.fields) {
    const item = element('div');
    item.append(element('dt', '', field.label), element('dd', '', field.text));
    facts.append(item);
  }
  content.append(facts, element('h4', '', 'Сообщения в Telegram'));
  const sources = element('ul', 'sources');
  for (const source of card.sources) {
    const item = element('li');
    const label = `${source.label} · #${source.id} ↗`;
    const note = [source.author, source.date].filter(Boolean).join(' · ');
    item.append(externalLink(telegram(source.id), label), element('span', 'source-note', note));
    for (const quote of source.quotes ?? []) item.append(element('blockquote', 'source-quote', quote));
    sources.append(item);
  }
  content.append(sources);

  if (card.links.length) {
    const links = element('ul', 'sources');
    for (const link of card.links) {
      const item = element('li');
      item.append(externalLink(link.url, link.label + ' ↗'));
      links.append(item);
    }
    content.append(element('h4', '', 'Материалы участников'), links);
  }

  details.append(summary, content);
  anchor.addEventListener('click', () => { details.open = true; });
  node.append(details);
  node.append(externalLink(telegram(card.sources[0].id), `К главному сообщению #${card.sources[0].id} ↗`, 'primary-source'));
  return node;
}

function render() {
  const query = searchWords(search.value);
  const selectedTopic = topicFilter.value === '' ? null : Number(topicFilter.value);
  const matches = ordered.filter(({ card, words }) =>
    (category === 'all' || sectionOf(card) === category) &&
    (selectedTopic === null || card.topics.includes(selectedTopic)) &&
    query.every(token => words.some(word => word.includes(token)))
  );
  for (const button of categoryNav.querySelectorAll('button')) {
    button.setAttribute('aria-pressed', String(button.dataset.value === category));
  }
  entries.replaceChildren(...matches.map(({ card }) => renderCard(card)));
  results.textContent = amount(matches.length, ['карточка', 'карточки', 'карточек']);
  clear.hidden = category === 'all' && selectedTopic === null && !search.value;
  empty.hidden = matches.length > 0;
}

function openLinkedCard() {
  const slug = location.hash.slice(1);
  if (!cards.some(card => card.id === slug)) return;

  let linked = document.getElementById(slug);
  if (!linked) {
    category = 'all';
    search.value = '';
    topicFilter.value = '';
    render();
    linked = document.getElementById(slug);
  }
  linked.querySelector('details').open = true;
  requestAnimationFrame(() => linked.scrollIntoView());
}

search.addEventListener('input', render);
topicFilter.addEventListener('change', render);
clear.addEventListener('click', () => {
  category = 'all';
  search.value = '';
  topicFilter.value = '';
  render();
  search.focus({ preventScroll: true });
});
window.addEventListener('hashchange', openLinkedCard);

renderStats();
renderNavigation();
render();
openLinkedCard();

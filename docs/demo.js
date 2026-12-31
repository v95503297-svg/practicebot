'use strict';
// A local illustration. The only state is one fictional booking in this tab.
const id = key => document.getElementById(key);
const times = ['10:00','13:00','16:00','18:00'];
const openings = [[0,2,3],[1,2],[0,1,3]];
const repo = 'https://github.com/v95503297-svg/practicebot';
let ru, stage, chosenDay, pending, booking;
const t = (en, ruText) => ru ? ruText : en;
const name = () => t('Anna','Анна');
const shortDate = day => t(['Tue 18','Wed 19','Thu 20'][day],['Вт, 18','Ср, 19','Чт, 20'][day]);
const date = day => shortDate(day) + t(' May',' мая');
const stamp = slot => date(slot.day) + ' · ' + times[slot.at] + ' (UTC+3)';
const same = (a,b) => a && b && a.day === b.day && a.at === b.at;
const available = day => openings[day].filter(at => !same(booking,{day,at}));
function text(tag, value, css) {
  const child = document.createElement(tag);
  child.textContent = value;
  if (css) child.className = css;
  return child;
}
function selectStage(next) {
  stage = next;
  render();
  id('message').focus({preventScroll:true});
}
function pickDay() {
  pending = null;
  chosenDay = null;
  selectStage('date');
}
function pickTime(day) {
  pending = null;
  chosenDay = day;
  selectStage('time');
}
function confirmTime(at) {
  pending = {day:chosenDay,at};
  selectStage('confirm');
}
function commit() {
  const moved = !!booking;
  booking = pending;
  pending = null;
  selectStage(moved ? 'moved' : 'booked');
}
function keep() {
  pending = null;
  chosenDay = booking.day;
  selectStage('kept');
}
function reset(focus) {
  booking = pending = chosenDay = null;
  stage = 'date';
  render();
  if (focus) id('message').focus({preventScroll:true});
}
function cancel() {
  booking = pending = chosenDay = null;
  selectStage('cancelled');
}
function button(label, action, css = '', note = '') {
  const node = text('button',label,css);
  node.type = 'button';
  if (note) node.append(text('span',note));
  node.addEventListener('click',action);
  id('choices').append(node);
}
function bubble(title, detail) {
  const node = id('message');
  node.replaceChildren(text('strong',title));
  if (detail) node.append(text('span',detail));
}
function renderChat() {
  id('choices').replaceChildren();
  const step = ['date','time','confirm'].indexOf(stage);
  const moving = step >= 0 && booking;
  id('progress').textContent = step < 0 ? t('Demo','Демо') : (step + 1) + ' / 3';
  id('request').textContent = moving ? t('Reschedule','Перенести встречу') : t('Book a session','Обычная запись');
  if (stage === 'date') {
    bubble(moving ? t('Choose a new date','Выберите новую дату') : t('Choose a date','Выберите дату'),
      moving ? t('Your current time is still held.','Текущая запись сохранится до подтверждения.') + '\n' + stamp(booking)
             : t('The available days are below.','На эти дни есть свободное время.'));
    openings.forEach((_,day) => {
      const n = available(day).length;
      if (n) button(date(day),()=>pickTime(day),'wide date', t(n + (n===1 ? ' time' : ' times'), n + (n===1 ? ' окно' : ' окна')) + '  →');
    });
  } else if (stage === 'time') {
    bubble(t('Choose a time','Выберите время'),date(chosenDay) + ' · UTC+3');
    available(chosenDay).forEach(at=>button(times[at],()=>confirmTime(at)));
    button(t('Another date','Другая дата'),pickDay,'wide');
  } else if (stage === 'confirm') {
    bubble(t('Check the details','Проверьте данные'),name() + ' · ' + t('50 min','50 минут') + '\n' + stamp(pending));
    button(moving ? t('Confirm new time','Подтвердить перенос') : t('Confirm booking','Подтвердить запись'),commit,'primary wide');
    button(t('Another date','Другая дата'),pickDay);
    button(t('Another time','Другое время'),()=>pickTime(chosenDay));
    if (!moving) button(t('Do not book','Не записываться'),()=>reset(true),'plain wide');
  } else if (stage === 'cancel') {
    id('request').textContent = t('Cancel session','Отменить запись');
    bubble(t('Cancel this session?','Отменить встречу?'),stamp(booking));
    button(t('Yes, cancel','Да, отменить'),cancel,'danger wide');
    button(t('Keep my booking','Оставить запись'),keep,'wide');
  } else if (stage === 'cancelled') {
    id('request').textContent = t('Confirm cancellation','Подтверждаю отмену');
    bubble(t('Booking cancelled','Запись отменена'),t('That time is available again.','Время снова свободно.'));
    button(t('Book another session','Записаться снова'),pickDay,'primary wide');
  } else {
    id('request').textContent = stage==='kept' ? t('My sessions','Мои записи') : t('Confirm','Подтверждаю');
    const title = stage==='moved' ? t('Session moved','Встреча перенесена') :
        stage==='kept' ? t('Your booking','Ваша запись') : t('You’re booked','Вы записаны!');
    bubble('✓  ' + title,stamp(booking) + '\n' + name() + ' · ' + t('50 min','50 минут'));
    button(t('Reschedule','Перенести встречу'),pickDay,'primary wide');
    button(t('Cancel session','Отменить запись'),()=>selectStage('cancel'),'wide');
  }
  if (moving) button(t('Keep original booking','Оставить исходную запись'),keep,'wide plain');
}
function renderCalendar() {
  const grid = id('grid');
  grid.replaceChildren(text('span',''));
  openings.forEach((_,day)=>grid.append(text('div',shortDate(day),'day'+(day===chosenDay?' active':''))));
  times.forEach((tm,at)=>{
    grid.append(text('div',tm,'time'));
    openings.forEach((slots,day)=>{
      const slot = {day,at};
      let state = 'open';
      let label = t('Free','Свободно');
      if (!slots.includes(at)) {state = 'off'; label = '';}
      if (same(slot,pending)) {state='selected'; label=t('Selected','Выбор');}
      if (same(slot,booking)) {state='booked'; label='✓ '+name();}
      const item = text('div',label,'slot '+state);
      if (!label) item.setAttribute('aria-hidden','true');
      else item.title = stamp(slot) + ' · ' + label;
      grid.append(item);
    });
  });
  id('legend').replaceChildren(...[t('Free','Свободно'),t('Selected','Выбрано'),t('Booked','Записано')].map(word=>text('span',word)));
  let insight = t('The practitioner marks openings in Google Calendar. Only those times appear in the chat.',
    'Специалист создаёт в Google Календаре события «Свободно». В чате доступны только эти часы.');
  if (stage==='time' || stage==='confirm') insight = t('Choosing a time does not reserve it. The bot checks availability again when you confirm.',
    'Выбор времени ещё не занимает окно. При подтверждении бот повторно проверяет, свободно ли оно.');
  if (booking) insight = t('The event now shows Anna’s name. Try rescheduling or cancelling it in the chat.',
    'В календаре появилось имя Анны. Попробуйте перенести или отменить встречу в чате.');
  if (booking && ['date','time','confirm'].includes(stage)) insight = t('The original booking stays in place until you confirm a new time.',
    'До подтверждения нового времени исходная запись остаётся в календаре.');
  if (stage==='moved') insight = t('Anna has the new time. The old time is available for another client.',
    'Анна записана на новое время. Предыдущее окно доступно другим клиентам.');
  if (stage==='cancel') insight = t('The session is still in the calendar. Confirm to release the time.',
    'Встреча пока в календаре. Окно освободится после подтверждения отмены.');
  if (stage==='cancelled') insight = t('The slot is free again. In the bot, clients on the waitlist can receive a notification.',
    'Окно снова свободно. В боте клиенты из листа ожидания могут получить уведомление.');
  id('insight').textContent = insight;
}
function render() {
  ru = location.hash.toLowerCase()==='#ru' || (!location.hash && navigator.language.startsWith('ru'));
  document.documentElement.lang = ru ? 'ru' : 'en';
  document.title = t('PracticeBot · Booking demo','Практика · Демо записи');
  for (const lang of ['ru','en']) {
    id('lang-'+lang).removeAttribute('aria-current');
    if (lang===document.documentElement.lang) id('lang-'+lang).setAttribute('aria-current','page');
  }
  id('code').href = repo + (ru ? '/blob/main/README.ru.md' : '');
  id('headline').textContent = t('Try booking a session','Попробуйте записаться на встречу');
  id('dek').textContent = t('Pick a time in the chat and watch the calendar. This demo uses fictional data and sends no messages.',
    'Выберите время в чате и посмотрите, как изменится календарь. Данные вымышлены, сообщения никуда не уходят.');
  id('client').textContent = t('Client · Telegram','Клиент · Telegram');
  id('botname').textContent = t('Anna’s chat','Чат Анны');
  id('professional').textContent = t('Practitioner · Google Calendar','Специалист · Google Календарь');
  id('month').textContent = t('May 2027','Май 2027');
  id('restart').textContent = t('Start over','Сначала');
  id('guide').textContent = t('Setup guide ↗','Как настроить бота ↗');
  id('guide').href = repo + '/blob/main/' + (ru ? 'SETUP.ru.md' : 'SETUP.md');
  id('note').textContent = t('This demo uses a fictional calendar. Download the English edition to run PracticeBot on your computer or server with your own Telegram bot and Google calendar.',
    'В демо используется вымышленный календарь. Скачайте русскую версию для своего компьютера или сервера и подключите собственного бота Telegram и отдельный Google Календарь.');
  id('download').textContent = t('Download English ZIP','Скачать ZIP на русском');
  id('download').href = repo + (ru ? '/archive/refs/tags/v0.2.0.zip' : '/releases/download/v0.2.0/PracticeBot-0.2.0-en.zip');
  id('support').textContent = t('♡  Support PracticeBot ↗','♡  Поддержать «Практику» ↗');
  id('author').textContent = t('Vitaliy Volkov · Telegram','Виталий Волков · Telegram');
  renderChat();
  renderCalendar();
}
id('reset').addEventListener('click',()=>reset(true));
window.addEventListener('hashchange',render);
reset(false);

/**
 * Qwen Plus — недельный лимит подписки в статус-баре десктопа.
 *
 * Данные — бэкенд плагина: ctx.rest('/usage') -> dashboard/plugin_api.py,
 * который ходит в приватные эндпоинты chat.qwen.ai с веб-JWT. Когда приложение
 * Qwen и вкладка закрыты, бэкенд сам обновляет сессию через refresh-cookie.
 * Токен остаётся на сервере, окну уходят только проценты и времена сброса.
 *
 * Чип: процент использованного недельного лимита + счётчик до сброса.
 * Цвет непрерывный: зелёный -> жёлтый -> красный по мере расхода.
 * Клик — принудительный опрос, иначе раз в 2 минуты.
 */
import { Codicon, STATUSBAR_AREAS, Tip, atom, cn, queryClient, useQuery, useValue } from '@hermes/plugin-sdk'
import { jsx, jsxs } from 'react/jsx-runtime'

const QUERY_KEY = ['qwen-limits', 'usage']
const POLL_MS = 120_000
const COLD_POLL_MS = 20_000
const TICK_MS = 30_000

const $now = atom(Date.now())

const LOCALES = {
  en: {
    name: 'Qwen limits',
    loading: 'Qwen …',
    week: 'week',
    used: 'used',
    remaining: 'remaining',
    resetIn: 'resets in',
    noReset: 'no reset time',
    plan: 'plan',
    resets: 'reset cards',
    resetsIn: 'cards expire in',
    refresh: 'Click — refresh now',
    noToken: 'No Qwen session: open the app or chat.qwen.ai and sign in',
    expired: 'Qwen session expired — open the app and sign in again',
    failed: 'Limits unavailable',
    unitMin: 'm',
    unitHour: 'h',
    unitDay: 'd'
  },
  ru: {
    name: 'Лимиты Qwen',
    loading: 'Qwen …',
    week: 'неделя',
    used: 'израсходовано',
    remaining: 'осталось',
    resetIn: 'сброс через',
    noReset: 'время сброса неизвестно',
    plan: 'план',
    resets: 'сбросов доступно',
    resetsIn: 'сбросы истекают через',
    refresh: 'Клик — обновить сейчас',
    noToken: 'Нет сессии Qwen: открой приложение или chat.qwen.ai и войди заново',
    expired: 'Сессия Qwen истекла — открой приложение и войди заново',
    failed: 'Лимиты недоступны',
    unitMin: 'м',
    unitHour: 'ч',
    unitDay: 'д'
  }
}

function windowOf(data) {
  const list = Array.isArray(data?.windows) ? data.windows : []

  return list.find((win) => Number.isFinite(Number(win?.used_percent))) ?? null
}

/** Обратный отсчёт от `resets_at_ms` до текущего тика; null — нет или прошло. */
function countdown(ms, now, t) {
  if (!Number.isFinite(ms) || ms <= 0) {
    return null
  }

  const totalMin = Math.floor((ms - now) / 60000)

  if (totalMin < 1) {
    return `<1${t('unitMin')}`
  }

  if (totalMin < 60) {
    return `${totalMin}${t('unitMin')}`
  }

  const hours = Math.floor(totalMin / 60)
  const min = totalMin % 60

  if (hours < 24) {
    return min ? `${hours}${t('unitHour')} ${min}${t('unitMin')}` : `${hours}${t('unitHour')}`
  }

  const days = Math.floor(hours / 24)
  const rest = hours % 24

  return rest ? `${days}${t('unitDay')} ${rest}${t('unitHour')}` : `${days}${t('unitDay')}`
}

/** Непрерывный градиент расхода: 0% — зелёный (hue 130), 100% — красный (hue 0).
 *  Светимость средняя, чтобы читалась и на тёмной, и на светлой теме. */
function gaugeStyle(pct) {
  const hue = Math.max(0, Math.min(130, 130 * (1 - pct / 100)))

  return { color: `hsl(${Math.round(hue)} 75% 52%)` }
}

function errorText(data, t) {
  const code = String(data?.error ?? '')

  if (code === 'no_token') {
    return t('noToken')
  }

  if (code === 'http_401' || code === 'not_logged_in') {
    return t('expired')
  }

  return `${t('failed')} (${code || '…'})`
}

function tipBody(data, win, now, t) {
  const row = (label, value, key) =>
    jsxs(
      'div',
      {
        className: 'flex items-center justify-between gap-3 tabular-nums',
        children: [
          jsx('span', { children: label }, 'l'),
          jsx('span', { className: 'text-(--ui-text-secondary)', children: value }, 'v')
        ]
      },
      key
    )
  const rows = [jsx('div', { className: 'font-medium', children: t('name') }, 'head')]

  if (!win) {
    rows.push(jsx('div', { children: errorText(data, t) }, 'err'))
  } else {
    const pct = Math.round(Number(win.used_percent))

    if (data?.level) {
      rows.push(row(t('plan'), String(data.level), 'plan'))
    }
    rows.push(row(t('week'), `${pct}% ${t('used')} · ${100 - pct}% ${t('remaining')}`, 'week'))
    rows.push(row(t('resetIn'), countdown(Number(win.resets_at_ms), now, t) ?? t('noReset'), 'reset'))
    if (Number.isFinite(Number(data?.resets_available))) {
      const exp = countdown(Number(data?.reset_expires_at_ms), now, t)
      const value = exp ? `${Number(data.resets_available)} · ${exp}` : String(data.resets_available)

      rows.push(row(exp ? t('resetsIn') : t('resets'), value, 'cards'))
    }
    if (data?.token_source) {
      rows.push(jsx('div', { className: 'text-(--ui-text-quaternary)', children: `token: ${data.token_source}` }, 'src'))
    }
  }
  rows.push(jsx('div', { className: 'text-(--ui-text-quaternary)', children: t('refresh') }, 'hint'))

  return jsxs('div', { className: 'flex flex-col gap-1', children: rows })
}

function LimitsChip({ ctx }) {
  const t = ctx.i18n.t
  const now = useValue($now)
  const { data } = useQuery({
    queryKey: QUERY_KEY,
    queryFn: () => ctx.rest('/usage'),
    refetchInterval: (query) => (windowOf(query.state.data) ? POLL_MS : COLD_POLL_MS),
    refetchIntervalInBackground: false,
    refetchOnWindowFocus: false,
    staleTime: 0
  })

  const win = windowOf(data)
  const pct = win ? Math.round(Number(win.used_percent)) : null
  const left = win ? countdown(Number(win.resets_at_ms), now, t) : null
  const failed = pct === null && Boolean(data?.error)

  return jsx(Tip, {
    label: tipBody(data, win, now, t),
    children: jsxs('button', {
      className: cn(
        'inline-flex h-full items-center gap-1 rounded-none px-1.5 text-[0.6875rem] tabular-nums transition-colors hover:text-foreground',
        pct === null && 'text-(--ui-text-quaternary)'
      ),
      style: pct === null ? undefined : gaugeStyle(pct),
      onClick: () => {
        void ctx
          .rest('/usage?refresh=1')
          .then((payload) => queryClient.setQueryData(QUERY_KEY, payload))
          .catch(() => {})
      },
      type: 'button',
      children: [
        jsx(Codicon, { name: 'pulse', size: '0.7rem' }, 'icon'),
        jsx(
          'span',
          { children: pct === null ? (failed ? 'Qwen —' : t('loading')) : `Qwen ${pct}%${left ? ` · ${left}` : ''}` },
          'label'
        )
      ]
    })
  })
}

const plugin = {
  id: 'qwen-limits',
  name: 'Qwen plan limits',
  description:
    'Чип в статус-баре: недельный лимит подписки Qwen Plus и время до сброса. Чем ближе к исчерпанию, тем краснее. Веб-JWT остаётся на бэкенде плагина.',
  register(ctx) {
    ctx.i18n.register(LOCALES)
    ctx.setInterval(() => $now.set(Date.now()), TICK_MS)
    ctx.register({
      id: 'chip',
      area: STATUSBAR_AREAS.right,
      order: 74,
      render: () => jsx(LimitsChip, { ctx })
    })
  }
}

export default plugin

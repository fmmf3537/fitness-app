import { useCallback, useEffect, useMemo, useState } from 'react'
import { Link, useNavigate } from 'react-router-dom'
import { api } from '../api/client'
import PageHeader from '../components/PageHeader'
import SyncButton from '../components/SyncButton'
import Badge from '../components/ui/Badge'
import Button from '../components/ui/Button'
import Card from '../components/ui/Card'
import ErrorState from '../components/ui/ErrorState'
import Skeleton from '../components/ui/Skeleton'
import { statusColor, statusLabel } from '../utils/status'
import { useCandidateQueue } from '../components/useCandidateQueue'
import usePullToRefresh from '../hooks/usePullToRefresh'

function currentMonth() {
  const d = new Date()
  return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, '0')}`
}

function todayStr() {
  const d = new Date()
  return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, '0')}-${String(d.getDate()).padStart(2, '0')}`
}

function shiftMonth(month, delta) {
  const [y, m] = month.split('-').map(Number)
  const d = new Date(y, m - 1 + delta, 1)
  return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, '0')}`
}

function parseIsoDate(iso) {
  const [y, m, d] = String(iso || '').split('-').map(Number)
  if (!y || !m || !d) return null
  return new Date(y, m - 1, d)
}

function formatTodayLabel(iso) {
  const date = parseIsoDate(iso)
  if (!date) return iso
  const weekday = '日一二三四五六'[date.getDay()]
  return `${date.getMonth() + 1}月${date.getDate()}日 周${weekday}`
}

function formatPlanDate(iso, today) {
  if (iso === today) return '今天'
  const date = parseIsoDate(iso)
  if (!date) return iso
  const weekday = '日一二三四五六'[date.getDay()]
  return `${date.getMonth() + 1}月${date.getDate()}日 周${weekday}`
}

function matchBadgeVariant(status) {
  if (status === 'auto_matched' || status === 'manual_matched') return 'green'
  if (status === 'pending') return 'amber'
  return 'indigo'
}

function planHeadline(day) {
  if (!day) return ''
  return day.title || day.plan_name || day.plan_ref || '训练计划'
}

function planMovementPreview(day, limit = 3) {
  const names = (day?.movements || []).map((mv) => mv.name).filter(Boolean)
  if (names.length === 0) return ''
  const shown = names.slice(0, limit).join(' · ')
  return names.length > limit ? `${shown} 等 ${names.length} 个动作` : shown
}

const WEEKDAYS = ['一', '二', '三', '四', '五', '六', '日']

export default function CalendarPage({ initialMonth, today: todayProp }) {
  const navigate = useNavigate()
  const { pendingCount, error: candidateError } = useCandidateQueue()
  const today = todayProp || todayStr()
  const todayMonth = today.slice(0, 7)
  const [month, setMonth] = useState(initialMonth || currentMonth())
  const [days, setDays] = useState([])
  const [todayDays, setTodayDays] = useState([])
  const [planDays, setPlanDays] = useState([])
  const [planError, setPlanError] = useState('')
  const [planLoading, setPlanLoading] = useState(true)
  const [error, setError] = useState('')
  const [loading, setLoading] = useState(true)
  const [todayLoading, setTodayLoading] = useState(true)
  const [receipt, setReceipt] = useState(null)

  const loadReceipt = useCallback(() => api('/api/training/sync-receipt')
    .then((data) => setReceipt(data.run || null))
    .catch(() => setReceipt(null)), [])

  const loadPlans = useCallback(() => {
    setPlanError('')
    setPlanLoading(true)
    return api('/api/plans/upcoming?days=14')
      .then((data) => setPlanDays(data.days || []))
      .catch((err) => {
        setPlanDays([])
        setPlanError(err.message || '计划加载失败')
      })
      .finally(() => setPlanLoading(false))
  }, [])

  const loadTodayMonth = useCallback(() => {
    setTodayLoading(true)
    return api(`/api/workouts/calendar?month=${todayMonth}`)
      .then((data) => setTodayDays(data.days || []))
      .catch(() => setTodayDays([]))
      .finally(() => setTodayLoading(false))
  }, [todayMonth])

  const load = useCallback(() => {
    setLoading(true)
    setError('')
    return api(`/api/workouts/calendar?month=${month}`)
      .then((data) => setDays(data.days || []))
      .catch((err) => setError(err.message))
      .finally(() => setLoading(false))
  }, [month])

  const refreshAll = useCallback(() => Promise.all([
    load(),
    month === todayMonth ? Promise.resolve() : loadTodayMonth(),
    loadPlans(),
    loadReceipt(),
  ]), [load, loadPlans, loadReceipt, loadTodayMonth, month, todayMonth])

  useEffect(() => {
    load()
  }, [load])

  useEffect(() => {
    loadReceipt()
    loadPlans()
  }, [loadPlans, loadReceipt])

  useEffect(() => {
    if (month === todayMonth) {
      setTodayDays(days)
      setTodayLoading(loading)
      return
    }
    loadTodayMonth()
  }, [days, loadTodayMonth, loading, month, todayMonth])

  const dayMap = useMemo(() => {
    const map = {}
    for (const d of days) map[d.date] = d
    return map
  }, [days])

  const todayWorkouts = useMemo(() => {
    const source = month === todayMonth ? days : todayDays
    return source.find((d) => d.date === today)?.workouts || []
  }, [days, month, today, todayDays, todayMonth])

  const todayPlan = useMemo(
    () => planDays.find((d) => d.date === today) || null,
    [planDays, today],
  )

  const nextPlan = useMemo(
    () => planDays.find((d) => d.date > today && !d.is_rest) || null,
    [planDays, today],
  )

  const cells = useMemo(() => {
    const [y, m] = month.split('-').map(Number)
    const first = new Date(y, m - 1, 1)
    const offset = (first.getDay() + 6) % 7
    const daysInMonth = new Date(y, m, 0).getDate()
    const result = []
    for (let i = 0; i < offset; i++) result.push(null)
    for (let d = 1; d <= daysInMonth; d++) {
      result.push(`${month}-${String(d).padStart(2, '0')}`)
    }
    return result
  }, [month])

  const isCurrentMonth = month === currentMonth()
  const { pulling, bind: pullBind } = usePullToRefresh(refreshAll)
  const trainedToday = todayWorkouts.length > 0
  const todayBusy = (todayLoading || planLoading) && todayWorkouts.length === 0

  let todayTitle = '今天还没有训练记录'
  let todayDetail = '同步后会出现在这里，也可以先看下面的月历。'
  if (trainedToday) {
    todayTitle = todayWorkouts.length === 1 ? '今天已训练' : `今天已训练 ${todayWorkouts.length} 次`
    todayDetail = '点进记录可看组次、心率和点评。'
  } else if (todayPlan && !todayPlan.is_rest) {
    todayTitle = '今天有训练计划'
    todayDetail = planHeadline(todayPlan)
  } else if (todayPlan?.is_rest) {
    todayTitle = '今天休息'
    todayDetail = nextPlan ? `下一次训练在 ${formatPlanDate(nextPlan.date, today)}` : '近期没有下一次训练计划。'
  }

  return (
    <div {...pullBind}>
      {pulling && <p role="status" className="mb-2 text-center text-xs text-brand-600">正在刷新日历…</p>}
      <PageHeader
        title="今天"
        subtitle={formatTodayLabel(today)}
      />

      <section className="mt-4 space-y-3" data-testid="today-panel" aria-label="今日训练">
        <Card testId="today-card" className="hover:shadow-card">
          {todayBusy ? (
            <div className="space-y-2">
              <Skeleton className="h-6 w-32" />
              <Skeleton className="h-4 w-48" />
            </div>
          ) : (
            <>
              <p className="text-[11px] font-semibold tracking-wide text-ink-500 dark:text-gray-400">今日状态</p>
              <h2 className="mt-1 text-xl font-black tracking-tight text-ink-900 dark:text-white">{todayTitle}</h2>
              <p className="mt-1 text-sm text-ink-600 dark:text-gray-300">{todayDetail}</p>
              {trainedToday && (
                <ul className="mt-3 space-y-2">
                  {todayWorkouts.map((w) => (
                    <li key={w.id}>
                      <Link
                        to={`/workouts/${w.id}`}
                        className="flex min-h-11 items-center justify-between gap-3 rounded-xl border border-line px-3 py-2 dark:border-gray-800"
                      >
                        <span className="min-w-0 truncate font-semibold text-ink-900 dark:text-gray-100">{w.title || '训练记录'}</span>
                        <Badge variant={matchBadgeVariant(w.match_status)}>{statusLabel(w.match_status)}</Badge>
                      </Link>
                    </li>
                  ))}
                </ul>
              )}
              {!trainedToday && todayPlan && !todayPlan.is_rest && planMovementPreview(todayPlan) && (
                <p className="mt-2 text-sm text-ink-600 dark:text-gray-300">{planMovementPreview(todayPlan)}</p>
              )}
              {!trainedToday && todayPlan && !todayPlan.is_rest && (
                <Link to="/plans" className="mt-3 inline-flex min-h-11 items-center text-sm font-semibold text-brand-700 dark:text-brand-300">
                  查看今日计划 →
                </Link>
              )}
            </>
          )}
        </Card>

        {pendingCount > 0 && (
          <div className="flex items-center justify-between gap-3 rounded-2xl border border-amber-200 bg-amber-50 p-3 text-sm text-amber-900 dark:border-amber-900 dark:bg-amber-950/50 dark:text-amber-200">
            <span><strong>{pendingCount} 条记录待确认</strong><span className="block text-xs">请检查是否为同一次训练</span></span>
            <Link className="shrink-0 rounded-xl px-3 py-2 font-semibold text-amber-800 hover:bg-amber-100 dark:text-amber-200 dark:hover:bg-amber-900" to="/candidates">
              去处理 →
            </Link>
          </div>
        )}
        {pendingCount === null && candidateError && (
          <p role="status" className="text-sm text-amber-700 dark:text-amber-300">
            待确认数量暂时无法刷新
          </p>
        )}

        <Card testId="next-plan-card" className="hover:shadow-card">
          <p className="text-[11px] font-semibold tracking-wide text-ink-500 dark:text-gray-400">下次训练</p>
          {planLoading ? (
            <div className="mt-2 space-y-2">
              <Skeleton className="h-6 w-36" />
              <Skeleton className="h-4 w-48" />
            </div>
          ) : planError ? (
            <p className="mt-1 text-sm text-amber-700 dark:text-amber-300">计划暂时无法加载</p>
          ) : nextPlan ? (
            <>
              <h2 className="mt-1 text-lg font-black text-ink-900 dark:text-white">{planHeadline(nextPlan)}</h2>
              <p className="mt-1 text-sm text-ink-600 dark:text-gray-300">{formatPlanDate(nextPlan.date, today)}</p>
              {planMovementPreview(nextPlan) && (
                <p className="mt-2 text-sm text-ink-600 dark:text-gray-300">{planMovementPreview(nextPlan)}</p>
              )}
              <Link to="/plans" className="mt-3 inline-flex min-h-11 items-center text-sm font-semibold text-brand-700 dark:text-brand-300">
                查看完整计划 →
              </Link>
            </>
          ) : (
            <p className="mt-1 text-sm text-ink-600 dark:text-gray-300">近期没有下一次训练计划。</p>
          )}
        </Card>

        <div data-testid="sync-row" className="min-w-0 max-md:w-full">
          <SyncButton onSynced={refreshAll} />
        </div>
      </section>

      {receipt && (
        <section className="mt-4 rounded-2xl border border-line bg-white p-4 text-sm dark:border-gray-800 dark:bg-gray-900" aria-label="最近同步回执">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <strong className="text-ink-900 dark:text-white">最近同步 · {receipt.date}</strong>
            <span className={receipt.status === 'failed' ? 'text-red-600' : 'text-emerald-700'}>
              {receipt.status === 'failed' ? '部分或全部失败' : '已完成'}
            </span>
          </div>
          {receipt.failed_step && <p className="mt-1 text-xs text-red-700">失败步骤：{receipt.failed_step}；已完成的数据仍保留</p>}
          {receipt.ai_failed && <p className="mt-1 text-xs text-amber-700">训练已同步，但 AI 点评生成失败，可稍后重试。</p>}
          {(receipt.workouts || []).length > 0 && <div className="mt-2 flex flex-wrap gap-2">
            {receipt.workouts.map((w) => <Link key={w.id} to={`/workouts/${w.id}`} className="text-brand-700 underline dark:text-brand-300">{w.title || '训练记录'}</Link>)}
          </div>}
        </section>
      )}

      <div
        data-testid="calendar-header"
        className="mb-3 mt-6 flex flex-wrap items-center justify-between gap-2"
      >
        <div className="flex min-w-0 items-center gap-1.5">
          <Button
            variant="secondary"
            ariaLabel="上个月"
            onClick={() => setMonth((m) => shiftMonth(m, -1))}
            className="h-9 w-9 rounded-xl px-0 text-lg shadow-card"
          >‹</Button>
          <h2 data-testid="current-month" className="shrink-0 whitespace-nowrap px-1 text-lg font-black tracking-tight text-ink-900 dark:text-white sm:px-2 sm:text-xl">
            {month.replace('-', ' 年 ')} 月
          </h2>
          <Button
            variant="secondary"
            ariaLabel="下个月"
            onClick={() => setMonth((m) => shiftMonth(m, 1))}
            className="h-9 w-9 rounded-xl px-0 text-lg shadow-card"
          >›</Button>
          {!isCurrentMonth && <Button variant="ghost" onClick={() => setMonth(currentMonth())} className="px-2">今</Button>}
        </div>
        {!loading && !error && (
          <p className="text-xs text-ink-500 dark:text-gray-400">本月已训练 {days.length} 天</p>
        )}
      </div>

      {error ? (
        <ErrorState
          testId="calendar-error"
          message={`加载失败：${error}`}
          onRetry={load}
        />
      ) : loading ? (
        <div className="grid grid-cols-7 gap-1">
          {Array.from({ length: 35 }, (_, i) => (
            <Skeleton key={i} className="h-16" />
          ))}
        </div>
      ) : (
        <>
          <div className="mb-2 flex flex-wrap gap-1.5 text-[11px] text-ink-500 dark:text-gray-300 sm:gap-2 sm:text-xs">
            <span className="inline-flex items-center rounded-full bg-emerald-50 px-2 py-1 text-emerald-700 dark:bg-emerald-950/50"><span aria-hidden="true" className="mr-1 h-2 w-2 rounded-full bg-emerald-500" />已匹配</span>
            <span className="inline-flex items-center rounded-full bg-brand-50 px-2 py-1 text-brand-700 dark:bg-brand-950/50"><span aria-hidden="true" className="mr-1 h-2 w-2 rounded-full bg-brand-500" />仅单源</span>
            <span className="inline-flex items-center rounded-full bg-amber-50 px-2 py-1 text-amber-700 dark:bg-amber-950/50"><span aria-hidden="true" className="mr-1 h-2 w-2 rounded-full bg-amber-500" />待确认</span>
          </div>
          <div className="grid grid-cols-7 gap-1 sm:gap-1.5">
            {WEEKDAYS.map((w) => (
              <div key={w} className="py-1 text-center text-xs font-medium text-ink-500 sm:text-sm">
                {w}
              </div>
            ))}
            {cells.map((date, i) =>
              date === null ? (
                <div key={`empty-${i}`} />
              ) : (
                (() => {
                  const trained = (dayMap[date]?.workouts?.length || 0) > 0
                  const isToday = date === today
                  const firstWorkout = (dayMap[date]?.workouts || [])[0]
                  return (
                    <button
                      key={date}
                      data-testid={`day-${date}`}
                      onClick={() => navigate(`/workouts?date=${date}`)}
                      className={`flex min-h-14 min-w-0 flex-col items-start rounded-xl border p-1 text-xs transition sm:min-h-20 sm:rounded-xl sm:p-1.5 sm:text-sm ${
                        trained
                          ? 'border-brand-200 bg-gradient-to-br from-brand-50 to-brand-50 font-semibold text-brand-800 hover:shadow-card dark:border-brand-800 dark:bg-brand-950/50 dark:text-brand-200'
                          : 'border-line bg-white text-ink-600 hover:-translate-y-0.5 hover:border-brand-300 hover:shadow-card dark:border-gray-800 dark:bg-gray-900'
                      } ${
                        isToday
                          ? 'ring-2 ring-brand-600 ring-offset-1 dark:ring-brand-400 dark:ring-offset-gray-950'
                          : ''
                      }`}
                    >
                      <span className={isToday ? 'font-black text-brand-700 dark:text-brand-300' : ''}>{Number(date.slice(-2))}</span>
                      <span className="mt-1 w-full space-y-0.5 overflow-hidden text-left">
                        {firstWorkout && (
                          <span
                            title={firstWorkout.title}
                            className="flex min-w-0 items-center gap-1 text-[10px] font-medium text-ink-600 dark:text-gray-200"
                          >
                            <span data-testid={`dot-${date}-${firstWorkout.match_status}`} className={`h-1.5 w-1.5 shrink-0 rounded-full ${statusColor(firstWorkout.match_status)}`} />
                            <span className="truncate">{firstWorkout.title}</span>
                          </span>
                        )}
                        {(dayMap[date]?.workouts?.length || 0) > 1 && <span className="block pl-2.5 text-[10px] text-brand-600">+{dayMap[date].workouts.length - 1}</span>}
                      </span>
                    </button>
                  )
                })()
              ),
            )}
          </div>
        </>
      )}
    </div>
  )
}

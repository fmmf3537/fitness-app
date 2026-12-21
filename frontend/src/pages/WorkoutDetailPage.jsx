import { useCallback, useEffect, useState } from 'react'
import { useNavigate, useParams } from 'react-router-dom'
import { api } from '../api/client'
import HeartRateChart from '../components/HeartRateChart'
import NextAdviceSection from '../components/NextAdviceSection'
import PageHeader from '../components/PageHeader'
import SessionReviewSection from '../components/SessionReviewSection'
import TrainingContextSection from '../components/TrainingContextSection'
import Button from '../components/ui/Button'
import Card from '../components/ui/Card'
import ConfirmDialog from '../components/ui/ConfirmDialog'
import ErrorState from '../components/ui/ErrorState'
import IconChip from '../components/ui/IconChip'
import { SkeletonText } from '../components/ui/Skeleton'
import { formatDateTime, formatDuration, statusLabel } from '../utils/status'

const TABS = [
  { key: 'fused', label: '融合' },
  { key: 'xunji', label: '训记原始' },
  { key: 'garmin', label: '佳明原始' },
]

const ACTIVITY_TYPE_LABELS = {
  strength_training: '力量训练',
  running: '跑步',
  walking: '步行',
  cycling: '骑行',
  hiking: '徒步',
  swimming: '游泳',
  indoor_cardio: '室内有氧',
  treadmill_running: '跑步机',
}

function activityTypeLabel(value) {
  if (!value) return ''
  return ACTIVITY_TYPE_LABELS[value] || String(value)
}

function isPrimitive(value) {
  return value == null || ['string', 'number', 'boolean'].includes(typeof value)
}

function formatRawValue(value) {
  if (value == null || value === '') return '-'
  if (typeof value === 'boolean') return value ? '是' : '否'
  return String(value)
}

function formatMaybeTime(value) {
  if (value == null || value === '') return ''
  if (typeof value === 'number' || /^\d{10,}$/.test(String(value))) {
    const n = Number(value)
    const ms = n < 1e12 ? n * 1000 : n
    return formatDateTime(ms)
  }
  return String(value)
}

function leftoverFields(data, skip) {
  if (!data || typeof data !== 'object') return []
  return Object.entries(data)
    .filter(([key, value]) => !skip.has(key) && isPrimitive(value) && value !== '' && value != null)
    .map(([key, value]) => ({ label: key, value: formatRawValue(value) }))
}

function FieldGrid({ fields }) {
  const visible = fields.filter((field) => field.value != null && field.value !== '' && field.value !== '-')
  if (visible.length === 0) return null
  return (
    <dl className="grid grid-cols-1 gap-2 sm:grid-cols-2">
      {visible.map((field) => (
        <div key={field.label} className="rounded-xl border border-line px-3 py-2 dark:border-gray-800">
          <dt className="text-[11px] text-ink-500 dark:text-gray-400">{field.label}</dt>
          <dd className="mt-0.5 break-words text-sm font-semibold text-ink-900 dark:text-gray-100">{field.value}</dd>
        </div>
      ))}
    </dl>
  )
}

function RawJsonDisclosure({ data }) {
  return (
    <details className="mt-3">
      <summary className="flex min-h-11 cursor-pointer items-center text-sm font-semibold text-brand-700 dark:text-brand-300">
        完整原始数据
      </summary>
      <pre className="mt-2 max-h-[32rem] overflow-auto rounded-lg bg-gray-900 p-4 text-xs text-gray-100 dark:bg-black dark:text-gray-300">
        {JSON.stringify(data, null, 2)}
      </pre>
    </details>
  )
}

function SummaryCard({ workout }) {
  const items = [
    { icon: 'clock', chip: 'violet', label: '时长', value: formatDuration(workout.duration_s) },
    { icon: 'flame', chip: 'amber', label: '热量', value: workout.calories != null ? `${workout.calories} 千卡` : '-' },
    { icon: 'heart', chip: 'blue', label: '平均心率', value: workout.avg_hr != null ? `${workout.avg_hr} bpm` : '-' },
    { icon: 'trend', chip: 'green', label: '最大心率', value: workout.max_hr != null ? `${workout.max_hr} bpm` : '-' },
  ]
  return (
    <div className="grid grid-cols-2 gap-2 sm:grid-cols-4" data-testid="summary-card">
      {items.map((item) => (
        <Card key={item.label} className="min-w-0 p-3 hover:shadow-card">
          <IconChip icon={item.icon} variant={item.chip} />
          <p className="mt-2 truncate text-lg font-black tracking-tight text-ink-900 dark:text-white">{item.value}</p>
          <p className="mt-0.5 text-[11px] text-ink-500 dark:text-gray-400">{item.label}</p>
        </Card>
      ))}
    </div>
  )
}

function formatSetLoad(set) {
  const weight = set.weight == null || set.weight === '' ? '-' : `${set.weight}${set.unit || ''}`
  const reps = set.reps == null || set.reps === '' ? '-' : set.reps
  return `${weight} × ${reps}`
}

function MovementsList({ movements, setHr }) {
  if (!movements || movements.length === 0) {
    return <p className="text-sm text-gray-600 dark:text-gray-400">无动作数据</p>
  }
  const hrMap = new Map(
    (setHr || []).map((r) => [`${r.movement_name}|${r.set_index}`, r]),
  )
  const showHr = Array.isArray(setHr) && setHr.length > 0
  const fmt = (v) => (v == null ? '-' : v)
  return (
    <div className="space-y-3" data-testid="movements-list">
      {showHr && (
        <p className="text-xs text-ink-500 dark:text-gray-400">心率 均/峰/恢复</p>
      )}
      {movements.map((mv, idx) => (
        <Card key={`${mv.name}-${idx}`} className="hover:shadow-card">
          <h3 className="font-bold text-ink-900 dark:text-gray-100">{mv.name}</h3>
          <ul className="mt-2 divide-y divide-line dark:divide-gray-800">
            {(mv.sets || []).map((s, i) => {
              const row = showHr ? hrMap.get(`${mv.name}|${i + 1}`) : null
              const cellText = row
                ? `${row.confidence === 'low' ? '~' : ''}${fmt(row.hr_avg)}/${fmt(row.hr_max)}/${fmt(row.hr_recovery_30s)}`
                : '-'
              const title =
                row && row.confidence === 'low'
                  ? '低置信度：佳明动作识别与训记动作不一致，心率仅供参考'
                  : '组中心率 均值/峰值/组后30s恢复（bpm）'
              return (
                <li key={i} className="flex flex-wrap items-baseline justify-between gap-x-3 gap-y-1 py-2.5" data-testid="set-row">
                  <div className="min-w-0">
                    <p className="text-sm font-semibold text-ink-900 dark:text-gray-100">
                      第 {i + 1} 组 · {formatSetLoad(s)}
                    </p>
                    <p className="mt-0.5 text-xs text-ink-500 dark:text-gray-400">
                      {s.rpe != null ? `RPE ${s.rpe}` : 'RPE -'}
                      {' · '}
                      {s.done ? '已完成' : '未完成'}
                    </p>
                  </div>
                  {showHr && (
                    <p
                      className="text-sm font-medium text-ink-600 dark:text-gray-300"
                      data-testid="set-hr-cell"
                      title={title}
                    >
                      {cellText}
                    </p>
                  )}
                </li>
              )
            })}
          </ul>
        </Card>
      ))}
    </div>
  )
}

function XunjiSource({ data }) {
  if (data == null) {
    return <p className="text-sm text-gray-600 dark:text-gray-400">无原始数据</p>
  }
  const skip = new Set(['movements', 'truncated', 'title', 'datestr', 'note', 'localid', 'start', 'end', 'started_at', 'ended_at', 'start_ms', 'end_ms'])
  const fields = [
    { label: '标题', value: data.title },
    { label: '日期', value: data.datestr },
    { label: '开始', value: formatMaybeTime(data.start || data.started_at || data.start_ms) },
    { label: '结束', value: formatMaybeTime(data.end || data.ended_at || data.end_ms) },
    { label: '备注', value: data.note },
    { label: '记录 ID', value: data.localid != null ? String(data.localid) : '' },
    ...leftoverFields(data, skip),
  ]
  return (
    <Card testId="xunji-raw" className="hover:shadow-card">
      <FieldGrid fields={fields} />
      {Array.isArray(data.movements) && data.movements.length > 0 && (
        <div className="mt-4">
          <MovementsList movements={data.movements} />
        </div>
      )}
      <RawJsonDisclosure data={data} />
    </Card>
  )
}

function GarminSource({ data }) {
  if (data == null) {
    return <p className="text-sm text-gray-600 dark:text-gray-400">无原始数据</p>
  }
  const summary = data.summary && typeof data.summary === 'object' ? data.summary : data
  const activityType = summary.activityType && typeof summary.activityType === 'object'
    ? summary.activityType.typeKey
    : summary.activityType
  const duration = summary.duration != null ? formatDuration(Math.round(Number(summary.duration))) : ''
  const calories = summary.calories != null ? `${Math.round(Number(summary.calories))} 千卡` : ''
  const avgHr = summary.averageHR != null ? `${Math.round(Number(summary.averageHR))} bpm` : ''
  const maxHr = summary.maxHR != null ? `${Math.round(Number(summary.maxHR))} bpm` : ''
  const distanceM = Number(summary.distance)
  const distance = Number.isFinite(distanceM) && distanceM > 0
    ? (distanceM >= 1000 ? `${(distanceM / 1000).toFixed(2)} 公里` : `${Math.round(distanceM)} 米`)
    : ''
  const details = data.details && typeof data.details === 'object' ? data.details : null
  const hrPoints = Array.isArray(details?.activityDetailMetrics)
    ? details.activityDetailMetrics.length
    : Array.isArray(details?.heartRateDTOs)
      ? details.heartRateDTOs.length
      : null
  const exerciseSets = data.exercise_sets && typeof data.exercise_sets === 'object' ? data.exercise_sets : null
  const setCount = Array.isArray(exerciseSets?.exerciseSets)
    ? exerciseSets.exerciseSets.length
    : summary.totalSets
  const fields = [
    { label: '活动名称', value: summary.activityName },
    { label: '类型', value: activityTypeLabel(activityType) },
    { label: '开始', value: summary.startTimeLocal },
    { label: '时长', value: duration },
    { label: '热量', value: calories },
    { label: '平均心率', value: avgHr },
    { label: '最大心率', value: maxHr },
    { label: '距离', value: distance },
    { label: '活动 ID', value: summary.activityId != null ? String(summary.activityId) : (data.activity_id != null ? String(data.activity_id) : '') },
    { label: '总组数', value: summary.totalSets != null ? String(summary.totalSets) : '' },
    { label: '有效组', value: summary.activeSets != null ? String(summary.activeSets) : '' },
    { label: '总次数', value: summary.totalReps != null ? String(summary.totalReps) : '' },
    { label: '心率采样', value: hrPoints != null ? `${hrPoints} 点` : '' },
    { label: '组次记录', value: setCount != null ? `${setCount} 条` : '' },
    ...leftoverFields(data, new Set(['summary', 'details', 'exercise_sets', 'activity_id'])),
  ]
  return (
    <Card testId="garmin-raw" className="hover:shadow-card">
      <FieldGrid fields={fields} />
      <RawJsonDisclosure data={data} />
    </Card>
  )
}

function MoreMenu({ deleting, onShowRaw, onDelete }) {
  return (
    <details className="relative shrink-0">
      <summary
        aria-label="更多操作"
        className="flex h-9 w-9 cursor-pointer list-none items-center justify-center rounded-xl bg-white/15 text-xl text-white backdrop-blur transition hover:bg-white/25"
      >
        ⋯
      </summary>
      <div className="absolute right-0 z-20 mt-2 w-48 overflow-hidden rounded-xl border border-gray-200 bg-white p-1 shadow-xl dark:border-gray-700 dark:bg-gray-900">
        <button type="button" onClick={onShowRaw} className="block min-h-11 w-full rounded-lg px-3 text-left text-sm hover:bg-gray-100 dark:hover:bg-gray-800">
          查看原始数据
        </button>
        <Button variant="danger" testId="delete-workout" disabled={deleting} onClick={onDelete} className="w-full justify-start border-0 shadow-none">
          {deleting ? '删除中…' : '删除此训练'}
        </Button>
      </div>
    </details>
  )
}

export default function WorkoutDetailPage() {
  const { id } = useParams()
  const navigate = useNavigate()
  const [workout, setWorkout] = useState(null)
  const [error, setError] = useState('')
  const [loading, setLoading] = useState(true)
  const [tab, setTab] = useState('fused')
  const [deleting, setDeleting] = useState(false)
  const [confirmOpen, setConfirmOpen] = useState(false)

  const load = useCallback(() => {
    setLoading(true)
    setError('')
    api(`/api/workouts/${id}`)
      .then(setWorkout)
      .catch((err) => setError(err.status === 404 ? '训练不存在' : err.message))
      .finally(() => setLoading(false))
  }, [id])

  useEffect(() => {
    load()
  }, [load])

  // V3-11：软删除（原始数据保留，可在「设置 → 已删除的训练」恢复）
  const handleDelete = async () => {
    setConfirmOpen(false)
    setDeleting(true)
    try {
      await api(`/api/workouts/${id}`, { method: 'DELETE' })
      navigate('/')
    } catch (err) {
      setError(`删除失败：${err.detail || err.message}`)
      setDeleting(false)
    }
  }

  if (loading) {
    return (
      <div>
        <PageHeader title="训练详情" subtitle="正在加载" back testId="workout-detail-header" />
        <div className="mt-4 space-y-3">
          <SkeletonText lines={4} testId="detail-skeleton" />
        </div>
      </div>
    )
  }
  if (error) {
    return (
      <div>
        <PageHeader title="训练详情" back testId="workout-detail-header" />
        <div className="mt-4">
          <ErrorState message={error} onRetry={load} testId="detail-error" />
        </div>
      </div>
    )
  }
  if (!workout) return null

  return (
    <div>
      <PageHeader
        title={workout.title}
        subtitle={`${workout.date} · ${statusLabel(workout.match_status)}`}
        back
        testId="workout-detail-header"
        right={(
          <MoreMenu
            deleting={deleting}
            onShowRaw={() => setTab('xunji')}
            onDelete={() => setConfirmOpen(true)}
          />
        )}
      />

      <div className="mt-4">
        <SummaryCard workout={workout} />
      </div>

      <div className="mt-4 flex gap-1 border-b border-gray-200 dark:border-gray-700">
        {TABS.map((t) => (
          <button
            key={t.key}
            role="tab"
            aria-selected={tab === t.key}
            onClick={() => setTab(t.key)}
            className={`min-h-[44px] px-4 text-sm font-medium transition-all duration-150 ${
              tab === t.key
                ? 'border-b-2 border-brand-600 text-brand-700 dark:text-brand-300'
                : 'text-gray-600 hover:text-gray-800 dark:text-gray-400'
            }`}
          >
            {t.label}
          </button>
        ))}
      </div>

      <div className="mt-4">
        {tab === 'fused' && (
          <div className="space-y-4">
            <MovementsList movements={workout.movements} setHr={workout.set_hr} />
            {workout.heart_rate && workout.heart_rate.length > 0 ? (
              <Card>
                <HeartRateChart data={workout.heart_rate} />
              </Card>
            ) : (
              <p className="text-sm text-gray-600 dark:text-gray-400">无心率数据</p>
            )}
            <SessionReviewSection workout={workout} />
            <NextAdviceSection workout={workout} />
            <TrainingContextSection workout={workout} />
          </div>
        )}
        {tab === 'xunji' && <XunjiSource data={workout.xunji_raw} />}
        {tab === 'garmin' && <GarminSource data={workout.garmin_raw} />}
      </div>

      <ConfirmDialog
        open={confirmOpen}
        title="确定删除这次训练吗？"
        description="关联的 AI 点评与下次建议会一并删除，原始数据保留，之后可在「设置 → 已删除的训练」中恢复。"
        danger
        onConfirm={handleDelete}
        onCancel={() => setConfirmOpen(false)}
      />
    </div>
  )
}

<script setup lang="ts">
/**
 * 千问办公 · 手机号纯协议登录后的会员领取进度弹窗（Steps 步骤条 + 阶段提示 + 提交回执查看页）。
 *
 * 数据源：GET /api/qwenwork/claim/status?account_id=...
 *         GET /api/qwenwork/claim/{id}/receipt （回执详情兜底拉取）
 * 补充动作（仅在卡在「等待阿里云绑定验证码」或「领取失败」时出现）：
 *   POST /api/qwenwork/claim/{id}/aliyun  { mode: 'send' | 'verify', phone, code }
 *   POST /api/qwenwork/claim/{id}/start
 */
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import { NImage, NInput, NModal, NStep, NSteps } from 'naive-ui'
import { Btn } from '@/components'
import { http } from '@/api/http'
import { copyText } from '@/composables/useCopy'
import { failureText } from '@/utils/error'
import { useI18n } from '@/i18n'

type ReceiptItem = { title?: string; price?: string; status?: string }

type ReceiptInfo = {
  shop_id?: string
  shop_name?: string
  shop_url?: string
  merchant_account?: string
  shop_platform?: string
  kind?: string
  share_code?: string
  invite_url?: string
  evidence_id?: string
  verification_status?: string
  submitted_at?: string
  shop_image?: string
  my_image?: string
  shop_image_url?: string
  my_image_url?: string
  items?: ReceiptItem[]
  already_had?: boolean
}

type ClaimStatusRow = {
  phase?: string
  label?: string
  message?: string
  plan_name?: string
  next_due_date?: string
  pending_phone?: string
  error?: string
  receipt?: ReceiptInfo | null
}

const props = defineProps<{
  show: boolean
  accountId: number
  uid?: string
  accountName?: string
}>()

const emit = defineEmits<{
  (event: 'update:show', value: boolean): void
  (event: 'finished'): void
}>()

const { t } = useI18n()

const row = ref<ClaimStatusRow>({})
const pollError = ref('')
const bindCode = ref('')
const bindPhone = ref('')
const bindBusy = ref(false)
const bindError = ref('')
const retryBusy = ref(false)
/** 弹窗内视图：steps=进度页 / receipt=提交回执查看页 */
const activeTab = ref<'steps' | 'receipt'>('steps')
const receiptLoading = ref(false)
const regenBusy = ref(false)
const receiptError = ref('')
const receiptDetail = ref<ReceiptInfo | null>(null)
let timer: ReturnType<typeof setTimeout> | null = null
let disposed = false

const phase = computed(() => String(row.value.phase || 'checking'))
const isDone = computed(() => phase.value === 'completed' || phase.value === 'already')
const isWaitingBind = computed(() => phase.value === 'waiting_bind_code')
const isFailed = computed(() => phase.value === 'failed')

/** 合并轮询带回的 receipt 与主动拉取的 receiptDetail，优先展示有完整图片的那份。 */
const receipt = computed<ReceiptInfo | null>(() => {
  const a = row.value.receipt || null
  const b = receiptDetail.value || null
  const merged: ReceiptInfo | null = !a ? b : !b ? a : {
    ...b,
    ...a,
    shop_image: a.shop_image || b.shop_image,
    my_image: a.my_image || b.my_image,
    shop_image_url: a.shop_image_url || b.shop_image_url,
    my_image_url: a.my_image_url || b.my_image_url,
  }
  if (!merged) return null
  const out = { ...merged }
  if (!out.shop_image_url && out.shop_image) {
    out.shop_image_url = `/api/qwenwork/claim/receipt-image?path=${encodeURIComponent(out.shop_image)}`
  }
  if (!out.my_image_url && out.my_image) {
    out.my_image_url = `/api/qwenwork/claim/receipt-image?path=${encodeURIComponent(out.my_image)}`
  }
  return out
})

const hasReceipt = computed(() => Boolean(receipt.value && (receipt.value.shop_id || receipt.value.shop_name)))

/** 当前激活到第几步（0-based，传给 n-steps 的 current 是 1-based）。 */
const stepCurrent = computed(() => {
  if (isDone.value) return 4
  switch (phase.value) {
    case 'waiting_bind_code':
    case 'activating':
      return 2
    case 'filling':
    case 'submitting':
      return 3
    case 'waiting_benefit':
      return 4
    default:
      return 2
  }
})

const stepsStatus = computed<'process' | 'finish' | 'error' | 'wait'>(() => {
  if (isDone.value) return 'finish'
  if (isFailed.value) return 'error'
  return 'process'
})

/** 各子步骤的补充描述。 */
const stepDescriptions = computed(() => [
  props.accountName || t('page.accounts.qwClaimStepLoginDone'),
  isWaitingBind.value
    ? t('page.accounts.qwClaimStepNeedBind')
    : stepCurrent.value > 2
      ? t('page.accounts.qwClaimStepAliyunOk')
      : t('page.accounts.qwClaimStepWorking'),
  ['filling', 'submitting'].includes(phase.value)
    ? String(row.value.message || t('page.accounts.qwClaimStepWorking'))
    : stepCurrent.value > 3 || isDone.value
      ? t('page.accounts.qwClaimStepShopOk')
      : '',
  isDone.value && row.value.plan_name
    ? t('page.accounts.qwClaimPlanDue', {
      plan: row.value.plan_name,
      due: String(row.value.next_due_date || '').slice(0, 10),
    })
    : isWaitingBind.value
      ? t('page.accounts.qwClaimWaitingPrereq')
      : '',
])

const bannerTone = computed(() => {
  if (isDone.value) return 'ok'
  if (isFailed.value || isWaitingBind.value) return 'warn'
  return 'info'
})

const verifyStatusLabel = computed(() => {
  const vs = String(receipt.value?.verification_status || '').toLowerCase()
  if (vs === 'passed') return t('page.accounts.qwReceiptStatusPassed')
  if (vs === 'rejected') return t('page.accounts.qwReceiptStatusRejected')
  return vs || t('page.accounts.qwReceiptStatusSubmitted')
})

function stopTimer(): void {
  if (timer) {
    clearTimeout(timer)
    timer = null
  }
}

function scheduleNext(delay = 2500): void {
  stopTimer()
  if (disposed || !props.show) return
  if (isDone.value || isFailed.value) return
  timer = setTimeout(() => void fetchStatus(), delay)
}

async function loadReceiptDetail(silent = true): Promise<void> {
  if (!props.accountId || receiptLoading.value) return
  receiptLoading.value = true
  try {
    const res = await http<{ receipt?: ReceiptInfo | null }>(
      'GET', `/api/qwenwork/claim/${props.accountId}/receipt`)
    if (disposed) return
    if (res?.receipt) receiptDetail.value = res.receipt
    receiptError.value = ''
  } catch (error) {
    if (!silent) receiptError.value = failureText(t('page.accounts.qwReceiptLoadFail'), error)
  } finally {
    receiptLoading.value = false
  }
}

async function fetchStatus(): Promise<void> {
  if (!props.accountId || disposed || !props.show) return
  try {
    const res = await http<{ status?: ClaimStatusRow | null }>(
      'GET', '/api/qwenwork/claim/status', { query: { account_id: props.accountId } })
    if (disposed || !props.show) return
    if (res?.status && Object.keys(res.status).length) {
      const nextRow = res.status
      // 状态轮询返回的 receipt 若尚未生成图片 url（例如已领取兜底），等主动拉一次
      row.value = nextRow
      if (nextRow.pending_phone && !bindPhone.value) {
        bindPhone.value = String(nextRow.pending_phone)
      }
      if (nextRow.receipt && !nextRow.receipt.shop_image_url && nextRow.receipt.shop_image) {
        nextRow.receipt.shop_image_url = `/api/qwenwork/claim/receipt-image?path=${encodeURIComponent(nextRow.receipt.shop_image)}`
      }
      if (nextRow.receipt && !nextRow.receipt.my_image_url && nextRow.receipt.my_image) {
        nextRow.receipt.my_image_url = `/api/qwenwork/claim/receipt-image?path=${encodeURIComponent(nextRow.receipt.my_image)}`
      }
      if (isDone.value) {
        emit('finished')
        if (!nextRow.receipt) void loadReceiptDetail(true)
      }
    } else if (phase.value === 'checking' && !row.value.phase) {
      // claim-status.json 里还没写入第一条状态（后台线程延迟 0.3s 启动），拉一次回执看历史记录
      void loadReceiptDetail(true)
    }
    pollError.value = ''
    scheduleNext(isWaitingBind.value ? 6000 : 2500)
  } catch (error) {
    pollError.value = failureText(t('page.accounts.qwClaimPollFailed'), error)
    scheduleNext(5000)
  }
}

async function regenerateImages(): Promise<void> {
  if (regenBusy.value || !props.accountId) return
  regenBusy.value = true
  receiptError.value = ''
  try {
    const res = await http<{ receipt?: ReceiptInfo | null }>(
      'POST', `/api/qwenwork/claim/${props.accountId}/receipt/regenerate`)
    if (res?.receipt) {
      // 加时间戳破浏览器图片缓存，确保立即看到新图
      const ts = Date.now()
      const r = res.receipt
      if (r.shop_image_url) r.shop_image_url += `&_t=${ts}`
      if (r.my_image_url) r.my_image_url += `&_t=${ts}`
      receiptDetail.value = r
      row.value = { ...row.value, receipt: r }
    }
  } catch (error) {
    receiptError.value = failureText(t('page.accounts.qwReceiptRegenFail'), error)
  } finally {
    regenBusy.value = false
  }
}

function openReceipt(): void {
  activeTab.value = 'receipt'
  void loadReceiptDetail(false)
}

async function copyTextSafe(text: string): Promise<void> {
  if (!text) return
  try {
    await copyText(text)
  } catch {
    // 复制失败不阻断查看
  }
}

async function sendBindSms(): Promise<void> {
  if (bindBusy.value) return
  bindBusy.value = true
  bindError.value = ''
  try {
    const res = await http<{ ok?: boolean; detail?: string }>(
      'POST', `/api/qwenwork/claim/${props.accountId}/aliyun`,
      { body: { mode: 'send', phone: bindPhone.value.trim(), code: '', captcha_token: '' } })
    if (res && res.ok === false) throw new Error(String(res.detail || t('page.accounts.qwClaimBindSendFail')))
    bindError.value = ''
  } catch (error) {
    bindError.value = failureText(t('page.accounts.qwClaimBindSendFail'), error)
  } finally {
    bindBusy.value = false
  }
}

async function submitBindCode(): Promise<void> {
  const code = bindCode.value.trim()
  if (!code || bindBusy.value) return
  bindBusy.value = true
  bindError.value = ''
  try {
    row.value = { ...row.value, phase: 'activating', label: t('page.accounts.qwClaimActivatingLabel'),
      message: t('page.accounts.qwClaimVerifyingBind') }
    const res = await http<{ ok?: boolean; authorized?: boolean; claim?: { status?: ClaimStatusRow } }>(
      'POST', `/api/qwenwork/claim/${props.accountId}/aliyun`,
      { body: { mode: 'verify', phone: bindPhone.value.trim(), code, captcha_token: '' } })
    if (res?.claim?.status) row.value = res.claim.status
    if (res?.authorized === false) {
      throw new Error(t('page.accounts.qwClaimBindNotAuthorized'))
    }
    bindCode.value = ''
    await fetchStatus()
  } catch (error) {
    bindError.value = failureText(t('page.accounts.qwClaimBindVerifyFail'), error)
    await fetchStatus()
  } finally {
    bindBusy.value = false
  }
}

async function retryClaim(): Promise<void> {
  if (retryBusy.value) return
  retryBusy.value = true
  try {
    await http('POST', `/api/qwenwork/claim/${props.accountId}/start`)
    row.value = { phase: 'checking', label: t('page.accounts.qwClaimChecking'), message: '' }
    activeTab.value = 'steps'
    await fetchStatus()
  } catch (error) {
    pollError.value = failureText(t('page.accounts.qwClaimRetryFail'), error)
  } finally {
    retryBusy.value = false
  }
}

function close(): void {
  stopTimer()
  emit('update:show', false)
}

watch(() => [props.show, props.accountId] as const, ([show]) => {
  stopTimer()
  row.value = {}
  pollError.value = ''
  bindError.value = ''
  bindCode.value = ''
  receiptDetail.value = null
  receiptError.value = ''
  activeTab.value = 'steps'
  if (show) void fetchStatus()
}, { immediate: true })

onBeforeUnmount(() => {
  disposed = true
  stopTimer()
})
</script>

<template>
  <n-modal
    :show="show"
    preset="card"
    class="qw-claim-modal"
    style="width: min(720px, 95vw)"
    :title="t('page.accounts.qwClaimTitle')"
    :mask-closable="true"
    @update:show="(value: boolean) => (value ? undefined : close())"
  >
    <div class="qw-claim">
      <!-- 视图切换标签：提交进度 / 提交回执查看 -->
      <div class="qw-claim__tabs">
        <button
          type="button"
          class="qw-claim__tab"
          :class="{ 'is-active': activeTab === 'steps' }"
          @click="activeTab = 'steps'"
        >
          {{ t('page.accounts.qwTabSteps') }}
        </button>
        <button
          type="button"
          class="qw-claim__tab"
          :class="{ 'is-active': activeTab === 'receipt' }"
          :disabled="!hasReceipt && !receiptLoading"
          @click="openReceipt"
        >
          {{ t('page.accounts.qwTabReceipt') }}
        </button>
        <span v-if="!hasReceipt && !receiptLoading" class="qw-claim__tab-hint">
          {{ t('page.accounts.qwTabReceiptPendingHint') }}
        </span>
      </div>

      <!-- ============ 视图 1：领取进度 Steps ============ -->
      <template v-if="activeTab === 'steps'">
        <n-steps :current="stepCurrent" :status="stepsStatus" size="small" class="qw-claim__steps">
          <n-step :title="t('page.accounts.qwClaimStepLogin')" :description="stepDescriptions[0]" />
          <n-step :title="t('page.accounts.qwClaimStepAliyun')" :description="stepDescriptions[1]" />
          <n-step :title="t('page.accounts.qwClaimStepShop')" :description="stepDescriptions[2]" />
          <n-step :title="t('page.accounts.qwClaimStepGift')" :description="stepDescriptions[3]" />
        </n-steps>

        <div class="qw-claim__banner" :data-tone="bannerTone">
          <div class="qw-claim__banner-title">
            <strong>{{ row.label || t('page.accounts.qwClaimChecking') }}</strong>
          </div>
          <p v-if="row.message" class="qw-claim__banner-msg">{{ row.message }}</p>
          <p v-else-if="isDone" class="qw-claim__banner-msg">
            {{ t('page.accounts.qwClaimDoneTip', { plan: row.plan_name || t('page.accounts.qwClaimMemberFallback') }) }}
          </p>
          <p v-else class="qw-claim__banner-msg">{{ t('page.accounts.qwClaimRunningTip') }}</p>
        </div>

        <!-- 已有回执时，在进度页也放一张小预览和快捷入口 -->
        <div v-if="hasReceipt && receipt" class="qw-claim__receipt-mini">
          <img
            v-if="receipt.shop_image_url"
            :src="receipt.shop_image_url"
            alt="shop evidence"
            class="qw-claim__mini-thumb"
            @click="openReceipt"
          />
          <div class="qw-claim__receipt-mini-meta">
            <div><strong>{{ receipt.shop_name || '—' }}</strong></div>
            <div class="qw-claim__muted">{{ t('page.accounts.qwReceiptShopId') }}：{{ receipt.shop_id || '—' }}</div>
            <Btn variant="quiet" size="sm" @click="openReceipt">{{ t('page.accounts.qwOpenReceiptBtn') }}</Btn>
          </div>
        </div>

        <!-- 需要补充阿里云绑定验证码时，直接在弹窗里发码、输码继续领取 -->
        <section v-if="isWaitingBind" class="qw-claim__bind">
          <p class="qw-claim__bind-hint">{{ t('page.accounts.qwClaimBindHint') }}</p>
          <div class="qw-claim__bind-row">
            <n-input
              v-model:value="bindPhone"
              :placeholder="t('page.accounts.phoneNumber')"
              maxlength="11"
              style="max-width: 170px"
            />
            <n-input
              v-model:value="bindCode"
              :placeholder="t('page.accounts.qwClaimBindCodePlaceholder')"
              maxlength="8"
              style="max-width: 160px"
              @keyup.enter="submitBindCode"
            />
            <Btn variant="default" :loading="bindBusy" @click="sendBindSms">
              {{ t('page.accounts.qwClaimSendBindCode') }}
            </Btn>
            <Btn variant="primary" :loading="bindBusy" :disabled="!bindCode.trim()" @click="submitBindCode">
              {{ t('page.accounts.qwClaimSubmitBindCode') }}
            </Btn>
          </div>
          <p v-if="bindError" class="qw-claim__error">{{ bindError }}</p>
        </section>

        <p v-if="pollError" class="qw-claim__error">{{ pollError }}</p>

        <div class="qw-claim__footer">
          <Btn v-if="isFailed" variant="default" :loading="retryBusy" @click="retryClaim">
            {{ t('page.accounts.qwClaimRetry') }}
          </Btn>
          <Btn variant="primary" @click="close">
            {{ isDone ? t('page.accounts.qwClaimDoneBtn') : t('page.accounts.qwClaimCloseBtn') }}
          </Btn>
        </div>
        <p v-if="!isDone" class="qw-claim__muted qw-claim__muted--right">{{ t('page.accounts.qwClaimBgTip') }}</p>
      </template>

      <!-- ============ 视图 2：提交回执查看页 ============ -->
      <template v-else>
        <div v-if="receiptLoading && !receipt" class="qw-claim__muted">{{ t('page.accounts.qwReceiptLoading') }}</div>
        <div v-else-if="!receipt" class="qw-claim__empty">
          <p>{{ t('page.accounts.qwReceiptEmpty') }}</p>
          <Btn variant="default" size="sm" :loading="receiptLoading" @click="loadReceiptDetail(false)">
            {{ t('page.accounts.qwReceiptRefresh') }}
          </Btn>
        </div>
        <template v-else>
          <div class="qw-claim__receipt-statusbar">
            <span class="qw-claim__badge" :class="String(receipt.verification_status) === 'passed' ? 'is-passed' : ''">
              {{ verifyStatusLabel }}
            </span>
            <span v-if="receipt.submitted_at" class="qw-claim__muted">
              {{ t('page.accounts.qwReceiptSubmittedAt') }}：{{ receipt.submitted_at }}
            </span>
            <Btn variant="quiet" size="sm" :loading="receiptLoading" @click="loadReceiptDetail(false)">
              {{ t('page.accounts.qwReceiptRefresh') }}
            </Btn>
            <Btn variant="default" size="sm" :loading="regenBusy" @click="regenerateImages">
              {{ t('page.accounts.qwReceiptRegenImages') }}
            </Btn>
          </div>

          <!-- 提交表单字段回显 -->
          <section class="qw-claim__section">
            <h4>{{ t('page.accounts.qwReceiptFormTitle') }}</h4>
            <dl class="qw-claim__kv">
              <div class="qw-claim__kv-item">
                <dt>{{ t('page.accounts.qwReceiptPlatform') }}</dt>
                <dd>{{ receipt.shop_platform || '闲鱼' }}</dd>
              </div>
              <div class="qw-claim__kv-item">
                <dt>{{ t('page.accounts.qwReceiptShopName') }}</dt>
                <dd>{{ receipt.shop_name || '—' }}</dd>
              </div>
              <div class="qw-claim__kv-item">
                <dt>{{ t('page.accounts.qwReceiptShopId') }}</dt>
                <dd class="qw-claim__mono">
                  {{ receipt.shop_id || '—' }}
                  <button v-if="receipt.shop_id" type="button" class="qw-claim__link-btn" @click="copyTextSafe(receipt.shop_id!)">复制</button>
                </dd>
              </div>
              <div class="qw-claim__kv-item">
                <dt>{{ t('page.accounts.qwReceiptMerchantAccount') }}</dt>
                <dd class="qw-claim__mono">{{ receipt.merchant_account || '—' }}</dd>
              </div>
              <div class="qw-claim__kv-item qw-claim__kv-item--full">
                <dt>{{ t('page.accounts.qwReceiptShopUrl') }}</dt>
                <dd>
                  <a v-if="receipt.shop_url" :href="receipt.shop_url" target="_blank" rel="noopener noreferrer" class="qw-claim__url">
                    {{ receipt.shop_url }}
                  </a>
                  <span v-else>—</span>
                  <button v-if="receipt.shop_url" type="button" class="qw-claim__link-btn" @click="copyTextSafe(receipt.shop_url!)">复制</button>
                </dd>
              </div>
              <div class="qw-claim__kv-item qw-claim__kv-item--full">
                <dt>{{ t('page.accounts.qwReceiptEvidenceId') }}</dt>
                <dd class="qw-claim__mono">{{ receipt.evidence_id || '—' }}</dd>
              </div>
              <div v-if="receipt.share_code" class="qw-claim__kv-item qw-claim__kv-item--full">
                <dt>{{ t('page.accounts.qwReceiptShareCode') }}</dt>
                <dd class="qw-claim__mono">{{ receipt.share_code }}</dd>
              </div>
            </dl>

            <!-- 随凭证提交的展示商品摘要 -->
            <div v-if="receipt.items && receipt.items.length" class="qw-claim__items">
              <div class="qw-claim__items-title">{{ t('page.accounts.qwReceiptItemsTitle') }}</div>
              <ul>
                <li v-for="(it, idx) in receipt.items" :key="idx">
                  <span class="qw-claim__item-title" :title="it.title">{{ it.title }}</span>
                  <span class="qw-claim__item-price">¥{{ it.price }}</span>
                </li>
              </ul>
            </div>
          </section>

          <!-- 上传给上游的凭证截图回显（支持点击放大查看 / 下载原图） -->
          <section class="qw-claim__section">
            <h4>{{ t('page.accounts.qwReceiptImagesTitle') }}</h4>
            <p class="qw-claim__muted" style="margin: 0 0 10px">{{ t('page.accounts.qwReceiptImagesHint') }}</p>
            <div v-if="receipt.shop_image_url || receipt.my_image_url" class="qw-claim__shots">
              <figure v-if="receipt.shop_image_url" class="qw-claim__shot">
                <n-image
                  :src="receipt.shop_image_url"
                  :preview-src="receipt.shop_image_url"
                  :alt="t('page.accounts.qwReceiptShopImg')"
                  object-fit="cover"
                  class="qw-claim__shot-img"
                />
                <figcaption>
                  <span>{{ t('page.accounts.qwReceiptShopImg') }}</span>
                  <a :href="receipt.shop_image_url" download="shop-evidence.png" target="_blank">{{ t('page.accounts.qwReceiptOpenRaw') }}</a>
                </figcaption>
              </figure>
              <figure v-if="receipt.my_image_url" class="qw-claim__shot">
                <n-image
                  :src="receipt.my_image_url"
                  :preview-src="receipt.my_image_url"
                  :alt="t('page.accounts.qwReceiptMyImg')"
                  object-fit="cover"
                  class="qw-claim__shot-img"
                />
                <figcaption>
                  <span>{{ t('page.accounts.qwReceiptMyImg') }}</span>
                  <a :href="receipt.my_image_url" download="my-evidence.png" target="_blank">{{ t('page.accounts.qwReceiptOpenRaw') }}</a>
                </figcaption>
              </figure>
            </div>
            <p v-else class="qw-claim__muted">{{ t('page.accounts.qwReceiptNoLocalImage') }}</p>
          </section>

          <p v-if="receiptError" class="qw-claim__error">{{ receiptError }}</p>

          <div class="qw-claim__footer">
            <Btn variant="default" @click="activeTab = 'steps'">{{ t('page.accounts.qwBackToSteps') }}</Btn>
            <Btn variant="primary" @click="close">{{ t('page.accounts.qwClaimDoneBtn') }}</Btn>
          </div>
        </template>
      </template>
    </div>
  </n-modal>
</template>

<style scoped>
.qw-claim {
  display: grid;
  gap: var(--sp-4);
  max-height: 78vh;
  overflow-y: auto;
  padding-right: 4px;
}
.qw-claim__tabs {
  display: flex;
  align-items: center;
  gap: 8px;
  border-bottom: 1px solid var(--border-soft);
  padding-bottom: 8px;
}
.qw-claim__tab {
  border: 1px solid var(--border-soft);
  background: transparent;
  color: inherit;
  border-radius: 6px;
  padding: 5px 12px;
  font-size: 13px;
  cursor: pointer;
}
.qw-claim__tab.is-active {
  background: rgba(79, 124, 255, 0.12);
  border-color: rgba(79, 124, 255, 0.45);
  color: #4f7cff;
  font-weight: 600;
}
.qw-claim__tab:disabled {
  opacity: 0.45;
  cursor: not-allowed;
}
.qw-claim__tab-hint {
  font-size: 12px;
  opacity: 0.6;
  margin-left: auto;
}
.qw-claim__steps {
  padding: var(--sp-2) 0 var(--sp-1);
}
.qw-claim__banner {
  padding: 12px 14px;
  border-radius: 8px;
  border: 1px solid var(--border-soft);
  background: var(--surface-2, rgba(127, 127, 127, 0.06));
}
.qw-claim__banner[data-tone='ok'] {
  border-color: rgba(34, 197, 94, 0.4);
  background: rgba(34, 197, 94, 0.08);
}
.qw-claim__banner[data-tone='warn'] {
  border-color: rgba(245, 158, 11, 0.45);
  background: rgba(245, 158, 11, 0.08);
}
.qw-claim__banner-title {
  font-size: 14px;
}
.qw-claim__banner-msg {
  margin: 6px 0 0;
  font-size: 13px;
  line-height: 1.6;
  word-break: break-word;
}
.qw-claim__receipt-mini {
  display: flex;
  gap: 12px;
  align-items: center;
  padding: 10px 12px;
  border: 1px solid var(--border-soft);
  border-radius: 8px;
}
.qw-claim__mini-thumb {
  width: 54px;
  height: 96px;
  object-fit: cover;
  object-position: top;
  border-radius: 6px;
  cursor: pointer;
  border: 1px solid var(--border-soft);
}
.qw-claim__receipt-mini-meta {
  display: grid;
  gap: 4px;
  font-size: 13px;
}
.qw-claim__bind {
  display: grid;
  gap: 8px;
  padding: 12px;
  border: 1px dashed rgba(245, 158, 11, 0.5);
  border-radius: 8px;
}
.qw-claim__bind-hint {
  margin: 0;
  font-size: 12px;
  opacity: 0.85;
}
.qw-claim__bind-row {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
  align-items: center;
}
.qw-claim__error {
  margin: 0;
  color: #ef4444;
  font-size: 12px;
  word-break: break-word;
}
.qw-claim__footer {
  display: flex;
  justify-content: flex-end;
  gap: 8px;
}
.qw-claim__muted {
  font-size: 12px;
  opacity: 0.7;
}
.qw-claim__muted--right {
  text-align: right;
  margin: -6px 0 0;
}

/* 回执查看页 */
.qw-claim__receipt-statusbar {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 10px;
}
.qw-claim__receipt-statusbar .qw-claim__muted {
  margin-right: auto;
}
.qw-claim__badge {
  display: inline-block;
  padding: 3px 10px;
  border-radius: 999px;
  font-size: 12px;
  background: rgba(245, 158, 11, 0.15);
  color: #d97706;
}
.qw-claim__badge.is-passed {
  background: rgba(34, 197, 94, 0.15);
  color: #16a34a;
}
.qw-claim__section {
  border: 1px solid var(--border-soft);
  border-radius: 8px;
  padding: 12px 14px;
}
.qw-claim__section h4 {
  margin: 0 0 10px;
  font-size: 13px;
}
.qw-claim__kv {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 10px 16px;
  margin: 0;
}
.qw-claim__kv-item {
  display: grid;
  gap: 3px;
  min-width: 0;
}
.qw-claim__kv-item--full {
  grid-column: 1 / -1;
}
.qw-claim__kv dt {
  font-size: 12px;
  opacity: 0.65;
}
.qw-claim__kv dd {
  margin: 0;
  font-size: 13px;
  word-break: break-all;
}
.qw-claim__mono {
  font-family: ui-monospace, SFMono-Regular, Consolas, monospace;
}
.qw-claim__url {
  color: #4f7cff;
  text-decoration: underline;
  margin-right: 6px;
}
.qw-claim__link-btn {
  border: none;
  background: transparent;
  color: #4f7cff;
  font-size: 12px;
  cursor: pointer;
  padding: 0 4px;
}
.qw-claim__items {
  margin-top: 12px;
  border-top: 1px dashed var(--border-soft);
  padding-top: 8px;
}
.qw-claim__items-title {
  font-size: 12px;
  opacity: 0.7;
  margin-bottom: 6px;
}
.qw-claim__items ul {
  margin: 0;
  padding: 0;
  list-style: none;
  display: grid;
  gap: 4px;
}
.qw-claim__items li {
  display: flex;
  justify-content: space-between;
  gap: 12px;
  font-size: 12px;
}
.qw-claim__item-title {
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.qw-claim__item-price {
  flex-shrink: 0;
  color: #ef4444;
}
.qw-claim__shots {
  display: flex;
  flex-wrap: wrap;
  gap: 18px;
  justify-content: flex-start;
}
.qw-claim__shot {
  margin: 0;
  display: grid;
  gap: 6px;
  width: 190px;
}
.qw-claim__shot-img {
  width: 190px;
  height: 346px;
  border-radius: 8px;
  overflow: hidden;
  border: 1px solid var(--border-soft);
  background: rgba(127, 127, 127, 0.08);
}
.qw-claim__shot figcaption {
  display: flex;
  justify-content: space-between;
  font-size: 12px;
}
.qw-claim__shot figcaption a {
  color: #4f7cff;
}
.qw-claim__empty {
  display: grid;
  gap: 10px;
  justify-items: start;
  padding: 18px 0;
}

@media (max-width: 600px) {
  .qw-claim__kv {
    grid-template-columns: 1fr;
  }
  .qw-claim__shot,
  .qw-claim__shot-img {
    width: 100%;
  }
  .qw-claim__shot-img {
    height: auto;
    max-height: 380px;
  }
}
</style>

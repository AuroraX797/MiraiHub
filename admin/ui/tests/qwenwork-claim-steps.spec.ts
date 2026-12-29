import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import QwenClaimStepsModal from '@/pages/accounts/QwenClaimStepsModal.vue'
import AddAccountDrawer from '@/pages/accounts/AddAccountDrawer.vue'
import { http } from '@/api/http'
import { verifyPhoneCode } from '@/api/account-add'

vi.mock('@/api/http', () => ({ http: vi.fn() }))
vi.mock('@/api/account-add', async (original) => ({
  ...await original<typeof import('@/api/account-add')>(),
  verifyPhoneCode: vi.fn(),
  validatePhoneForm: vi.fn(() => ({})),
}))
vi.mock('@/composables', () => ({ useToast: () => ({ success: vi.fn(), error: vi.fn(), info: vi.fn() }) }))

const httpMock = vi.mocked(http)
const mounted: ReturnType<typeof mount>[] = []

afterEach(() => {
  mounted.splice(0).forEach(w => w.unmount())
})

beforeEach(() => {
  vi.useFakeTimers()
  httpMock.mockReset()
  vi.mocked(verifyPhoneCode).mockReset()
})

afterEach(() => {
  vi.useRealTimers()
})

function mountModal(statusRow: Record<string, unknown> | null) {
  httpMock.mockImplementation(async () => ({ status: statusRow }))
  const wrapper = mount(QwenClaimStepsModal, {
    props: { show: true, accountId: 662, accountName: '测试号' },
    global: {
      stubs: {
        teleport: true,
        Modal: { name: 'NModal', props: ['show'], template: '<div v-if="show" class="modal"><slot/></div>' },
        Steps: { name: 'NSteps', props: ['current', 'status'], template: '<div class="n-steps"><slot/></div>' },
        Step: { name: 'NStep', props: ['title', 'description'], template: '<div class="n-step">{{ title }} {{ description }}</div>' },
        Input: {
          name: 'NInput',
          props: ['value'],
          emits: ['update:value'],
          template: '<input :value="value" @input="$emit(\'update:value\', $event.target.value)" />',
        },
        Btn: { name: 'Btn', props: ['disabled'], template: '<button class="btn" :disabled="disabled" @click="$emit(\'click\')"><slot/></button>' },
        NImage: { name: 'NImage', props: ['src'], template: '<img class="n-image" :src="src" />' },
        Image: { name: 'NImage', props: ['src'], template: '<img class="n-image" :src="src" />' },
      },
    },
  })
  mounted.push(wrapper)
  return wrapper
}

describe('QwenClaimStepsModal', () => {
  it('renders 4 NSteps with finish status and plan detail when membership is granted', async () => {
    const wrapper = mountModal({
      phase: 'completed', label: '已完成',
      message: '纯协议领取成功：个人标准版（到期 2027-01-29）',
      plan_name: '个人标准版', next_due_date: '2027-01-29T14:27:56+08:00',
    })
    await flushPromises()
    expect(wrapper.text()).toContain('已完成')
    expect(wrapper.text()).toContain('个人标准版')
    expect(wrapper.text()).toContain('2027-01-29')
    expect(wrapper.findComponent({ name: 'NSteps' }).exists()).toBe(true)
    expect(wrapper.findAllComponents({ name: 'NStep' })).toHaveLength(4)
    expect(wrapper.findComponent({ name: 'NSteps' }).props('current')).toBe(4)
    expect(wrapper.findComponent({ name: 'NSteps' }).props('status')).toBe('finish')
  })

  it('shows inline bind-code form when waiting for aliyun bind code and submits code', async () => {
    const wrapper = mountModal({
      phase: 'waiting_bind_code', label: '等待阿里云绑定验证码',
      message: '需要绑定阿里云账号授权才能发放会员', pending_phone: '13800138000',
    })
    await flushPromises()
    expect(wrapper.findComponent({ name: 'NSteps' }).props('current')).toBe(2)
    expect(wrapper.text()).toContain('发绑定验证码')

    // Fill code and click "提交并继续领取"
    const codeInput = wrapper.find('input[placeholder]')
    const inputs = wrapper.findAll('input')
    const target = inputs.find(i => i.attributes('placeholder') === '阿里云绑定验证码') || inputs[inputs.length - 1]
    await target.setValue('654321')
    await flushPromises()
    httpMock.mockClear()
    const postResponses = [
      { ok: true, authorized: true, claim: { status: { phase: 'completed', label: '已完成', message: '已到账' } } },
      { status: { phase: 'completed', label: '已完成', message: '已到账' } },
    ]
    httpMock.mockImplementation(async (method: string) => {
      if (method === 'POST') return postResponses.shift() || {}
      return { status: { phase: 'completed', label: '已完成', message: '已到账' } }
    })
    const submitBtn = wrapper.findAll('.btn').find(b => b.text().includes('提交并继续领取'))
    expect(submitBtn).toBeTruthy()
    await submitBtn!.trigger('click')
    await flushPromises()

    const postCalls = httpMock.mock.calls.filter(c => c[0] === 'POST')
    expect(postCalls).toHaveLength(1)
    expect(postCalls[0][1]).toBe('/api/qwenwork/claim/662/aliyun')
    expect(postCalls[0][2]).toMatchObject({ body: { mode: 'verify', code: '654321' } })
    expect(wrapper.text()).toContain('已到账')
  })

  it('shows submission receipt view with shop fields, link and uploaded screenshots', async () => {
    httpMock.mockImplementation(async (method: string, url: string) => {
      if (method === 'GET' && url.includes('/receipt')) {
        return {
          ok: true,
          receipt: {
            shop_id: 'shop-uuid-1',
            shop_name: '测试闲鱼小店',
            shop_url: 'https://www.goofish.com/personal?userId=123456',
            merchant_account: '123456',
            shop_platform: '闲鱼',
            evidence_id: 'ev-uuid-1',
            verification_status: 'passed',
            submitted_at: '2026-12-29 14:00:00',
            shop_image: 'u/shop-1.png',
            my_image: 'u/my-1.png',
          },
        }
      }
      return {
        status: {
          phase: 'completed', label: '已完成', plan_name: '个人标准版', next_due_date: '2027-01-29',
          receipt: {
            shop_id: 'shop-uuid-1', shop_name: '测试闲鱼小店',
            shop_url: 'https://www.goofish.com/personal?userId=123456',
            merchant_account: '123456', verification_status: 'passed',
            shop_image_url: '/api/qwenwork/claim/receipt-image?path=u%2Fshop-1.png',
            my_image_url: '/api/qwenwork/claim/receipt-image?path=u%2Fmy-1.png',
          },
        },
      }
    })
    const wrapper = mount(QwenClaimStepsModal, {
      props: { show: true, accountId: 662, accountName: '测试号' },
      global: {
        stubs: {
          teleport: true,
          Modal: { props: ['show'], template: '<div v-if="show" class="modal"><slot/></div>' },
          Steps: { template: '<div><slot/></div>' },
          Step: true,
          Input: true,
          Btn: { props: ['disabled'], template: '<button class="btn" :disabled="disabled" @click="$emit(\'click\')"><slot/></button>' },
          NImage: { name: 'NImage', props: ['src'], template: '<img class="n-image" :src="src" />' },
          Image: { name: 'NImage', props: ['src'], template: '<img class="n-image" :src="src" />' },
        },
      },
    })
    mounted.push(wrapper)
    await flushPromises()

    // 进度页上出现回执摘要与「查看提交回执」按钮
    expect(wrapper.text()).toContain('shop-uuid-1')
    const openBtn = wrapper.findAll('.btn').find(b => b.text().includes('查看提交回执'))
    expect(openBtn).toBeTruthy()
    await openBtn!.trigger('click')
    await flushPromises()

    // 进入「提交回执详情」标签页：回显表单字段 + 链接 + 两张截图
    expect(wrapper.text()).toContain('提交表单信息回显')
    expect(wrapper.text()).toContain('测试闲鱼小店')
    expect(wrapper.text()).toContain('https://www.goofish.com/personal?userId=123456')
    expect(wrapper.text()).toContain('ev-uuid-1')
    expect(wrapper.text()).toContain('审核通过')
    const link = wrapper.find('a[href^="https://www.goofish.com/"]')
    expect(link.attributes('href')).toBe('https://www.goofish.com/personal?userId=123456')
    const imgs = wrapper.findAll('img.n-image')
    expect(imgs).toHaveLength(2)
    expect(imgs[0].attributes('src')).toContain('receipt-image')
  })
})

describe('AddAccountDrawer -> QwenClaimStepsModal integration', () => {
  it('opens Steps modal for qwenwork phone verify with account_id instead of plain toast close', async () => {
    vi.mocked(verifyPhoneCode).mockResolvedValue({
      ok: true, account_id: 888, uid: 'u-888', name: '会员号',
    })
    const wrapper = mount(AddAccountDrawer, {
      props: {
        show: true,
        kind: 'phone',
        spec: { id: 'qwenwork', auth: { kind: 'phone', send: { path: '/api/qwenwork/auth/phone/send' }, verify: { path: '/api/qwenwork/auth/phone/verify' } } },
        platformName: '千问办公',
      },
      global: {
        stubs: {
          FormDrawer: { props: ['show'], template: '<div v-if="show" class="drawer"><slot/><button class="submit" @click="$emit(\'submit\')">go</button></div>' },
          FormField: { template: '<div><slot/></div>' },
          Btn: { props: ['disabled'], template: '<button class="btn" :disabled="disabled"><slot/></button>' },
          NInput: true,
          NSelect: true,
          NModal: true,
          QwenClaimStepsModal: { props: ['show', 'accountId'], template: '<div class="qw-modal" :data-account="accountId" :data-show="show" />' },
        },
      },
    })
    mounted.push(wrapper)
    await wrapper.find('.submit').trigger('click')
    await flushPromises()

    const modal = wrapper.find('.qw-modal')
    expect(modal.exists()).toBe(true)
    expect(modal.attributes('data-show')).toBe('true')
    expect(modal.attributes('data-account')).toBe('888')
    expect(wrapper.emitted('added')).toHaveLength(1)
    expect(wrapper.emitted('update:show')).toContainEqual([false])
  })

  it('keeps legacy toast-and-close for non-qwenwork phone verify', async () => {
    vi.mocked(verifyPhoneCode).mockResolvedValue({ ok: true, account_id: 999, name: '普通号' })
    const wrapper = mount(AddAccountDrawer, {
      props: {
        show: true, kind: 'phone',
        spec: { id: 'quwork', auth: { kind: 'phone', send: { path: '/api/quwork/login/code' }, verify: { path: '/api/quwork/login' } } },
        platformName: 'QuWork',
      },
      global: {
        stubs: {
          FormDrawer: { props: ['show'], template: '<div v-if="show"><slot/><button class="submit" @click="$emit(\'submit\')">go</button></div>' },
          FormField: { template: '<div><slot/></div>' },
          Btn: { props: ['disabled'], template: '<button class="btn" :disabled="disabled"><slot/></button>' },
          NInput: true, NSelect: true, NModal: true,
          QwenClaimStepsModal: { props: ['show'], template: '<div class="qw-modal" :data-show="show" />' },
        },
      },
    })
    mounted.push(wrapper)
    await wrapper.find('.submit').trigger('click')
    await flushPromises()
    expect(wrapper.find('.qw-modal').attributes('data-show')).toBe('false')
  })
})

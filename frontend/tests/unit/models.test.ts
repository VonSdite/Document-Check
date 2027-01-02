import { afterEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import ModelEditor from '@/features/models/ModelEditor.vue'
import ProviderFields from '@/features/models/ProviderFields.vue'
import { normalizeChatCompletionsEndpoint } from '@/features/models/provider'
import { mergeFetched, normalizeModels } from '@/features/models/configuration'
import { modelsApi } from '@/api/models'

vi.mock('@/api/models', () => ({
  modelsApi: {
    reveal: vi.fn(),
    discover: vi.fn(),
    test: vi.fn(),
    verify: vi.fn(),
    cancel: vi.fn().mockResolvedValue({}),
  },
}))
HTMLDialogElement.prototype.showModal = function () {
  this.open = true
}
HTMLDialogElement.prototype.close = function () {
  this.open = false
}
afterEach(() => {
  document.body.innerHTML = ''
  vi.clearAllMocks()
})

describe('模型配置', () => {
  it('根地址、基础路径和完整地址统一为请求端点', () => {
    for (const [input, output] of [
      ['http://127.0.0.1:31943', 'http://127.0.0.1:31943/v1/chat/completions'],
      [' https://example.test/v1/// ', 'https://example.test/v1/chat/completions'],
      ['https://example.test/proxy/v1/', 'https://example.test/proxy/v1/chat/completions'],
      [
        'https://example.test/v1/chat/completions?mode=test',
        'https://example.test/v1/chat/completions?mode=test',
      ],
    ])
      expect(normalizeChatCompletionsEndpoint(input)).toBe(output)
  })
  it('无效地址保留给用户纠正', () => {
    for (const input of [
      '',
      'example.test/v1',
      'ftp://example.test',
      'https:///v1',
      'http://[::1',
      'http://example.test:invalid/v1',
    ])
      expect(normalizeChatCompletionsEndpoint(input)).toBe(input)
  })
  it('同名的思考开关配置分别保留，重复项和空行合并', () => {
    expect(
      normalizeModels([
        { model_name: ' a ' },
        { model_name: 'a' },
        { model_name: 'a', force_disable_thinking: true },
        { model_name: '' },
      ]),
    ).toHaveLength(2)
  })
  it('拉取结果取消某项时保留未返回的模型和关闭思考配置', () => {
    const current = normalizeModels([
      { model_name: 'a' },
      { model_name: 'a', force_disable_thinking: true },
      { model_name: 'b', reasoning_effort: 'high' },
    ])
    const result = mergeFetched(current, ['a', 'c'], ['c'])
    expect(result.map((row) => [row.model_name, row.force_disable_thinking])).toEqual([
      ['a', true],
      ['b', false],
      ['c', false],
    ])
    expect(result[1].reasoning_effort).toBe('high')
  })
  it('扩展按 ID 增量加入，保留未勾选项、手动项与思考设置', () => {
    const current = normalizeModels([
      { model_name: 'a', reasoning_effort: 'high' },
      { model_name: 'a', force_disable_thinking: true },
      { model_name: 'manual' },
    ])
    const merged = mergeFetched(current, ['a', 'new'], ['new'], true)
    expect(merged.slice(0, 3)).toEqual(current)
    expect(merged[3].model_name).toBe('new')
  })
  function editor(extraType = false, savedKey = false) {
    const form = document.createElement('form')
    form.className = 'provider-modal-form'
    form.dataset.fetchModelsUrl = '/models/fetch'
    form.dataset.testModelUrl = '/models/test'
    form.dataset.verifyUrl = '/models/verify'
    form.dataset.cancelUrl = '/models/cancel'
    form.dataset.revealUrl = '/models/reveal'
    form.innerHTML = '<div id="editor"></div>'
    if (savedKey)
      form.insertAdjacentHTML('afterbegin', '<input type="hidden" name="provider_id" value="3">')
    document.body.append(form)
    const wrapper = mount(ModelEditor, {
      attachTo: form.querySelector('#editor')!,
      props: {
        form,
        types: [
          {
            id: 'openai',
            name: 'OpenAI 兼容',
            fields: [
              { name: 'api_base', label: 'API 地址', type: 'text', required: true },
              { name: 'api_key', label: 'API Key', type: 'secret' },
            ],
            capabilities: {
              fetch_models: true,
              manual_models: true,
              test_model: true,
              reasoning_effort: true,
              disable_thinking: true,
            },
          },
          ...(extraType
            ? [
                {
                  id: 'sample',
                  name: '测试账号',
                  fields: [{ name: 'password', label: '密码', type: 'secret' as const }],
                  capabilities: { verify_account: true, manual_models: true },
                },
              ]
            : []),
        ],
        settings: {
          config: { api_base: 'https://example.test' },
          revision: savedKey ? 2 : undefined,
          secret_names: savedKey ? ['api_key'] : [],
        },
        initial: [
          { model_name: 'model-a', reasoning_effort: 'high', force_disable_thinking: false },
        ],
      },
    })
    if (!savedKey) form.querySelector<HTMLInputElement>('[name=api_key]')!.value = 'example-key'
    return { form, wrapper }
  }
  it('优先显示清单占位提示，缺省时使用字段标签，保密字段不会回填', () => {
    const wrapper = mount(ProviderFields, {
      props: {
        form: document.createElement('form'),
        provider: {
          id: 'demo',
          name: '示例',
          capabilities: {},
          fields: [
            { name: 'user', type: 'text', label: '账号' },
            { name: 'password', type: 'secret', label: '密码', placeholder: '工作区密码' },
            { name: 'count', type: 'number', label: '次数', placeholder: '1 到 10' },
            { name: 'zone', type: 'select', label: '区域', options: ['east'] },
          ],
        },
        settings: { secret_names: ['password'] },
        hints: {},
        dialogId: 'test',
      },
    })
    expect(wrapper.get('[name=field_user]').attributes('placeholder')).toBe('请输入账号')
    const password = wrapper.get<HTMLInputElement>('[name=field_password]')
    expect(password.attributes('placeholder')).toBe('工作区密码')
    expect(password.element.value).toBe('')
    expect(wrapper.get('[name=field_count]').attributes('placeholder')).toBe('1 到 10')
    expect(wrapper.get('[name=field_zone] option').text()).toBe('请输入区域')
    wrapper.unmount()
  })
  it('沿用已存密钥时隐藏提示，仅在输入新密钥或更换地址时提示', async () => {
    const { form, wrapper } = editor(false, true)
    form.dataset.credentialNotice = '暂时无法保存凭据，请联系管理员恢复凭据服务。'
    const key = wrapper.get('[name=api_key]')
    const address = wrapper.get('[name=api_base]')
    const note = () => wrapper.find('[role=note]')
    expect(note().exists()).toBe(false)
    await wrapper.get('[data-model-name]').setValue('model-b')
    expect(note().exists()).toBe(false)
    await key.setValue('new-value')
    expect(note().text()).toBe(form.dataset.credentialNotice)
    expect(key.attributes('aria-describedby')).toBe(note().attributes('id'))
    await key.setValue('')
    expect(note().exists()).toBe(false)
    await address.setValue('https://other.test')
    expect(note().text()).toContain('新地址不会沿用原 API Key')
    expect(key.attributes('placeholder')).toBe('请输入API Key')
    expect(wrapper.text()).not.toContain('留空不变')
    await address.setValue('https://example.test/v1/chat/completions')
    expect(note().exists()).toBe(false)
    expect(key.attributes('placeholder')).toBe('请输入API Key')
    expect(wrapper.text()).not.toContain('已设置')
    wrapper.unmount()
  })
  it('仅在点击时查看保存的 Key，预览不参与表单提交，切换地址后立即收起', async () => {
    vi.mocked(modelsApi.reveal).mockResolvedValueOnce({ value: 'stored-key' })
    const { form, wrapper } = editor(false, true)
    expect(modelsApi.reveal).not.toHaveBeenCalled()
    await wrapper.get('.password-toggle').trigger('click')
    await flushPromises()
    expect(modelsApi.reveal).toHaveBeenCalledWith(
      '/models/reveal',
      { provider_id: '3', revision: 2, field: 'api_key' },
      expect.any(AbortSignal),
    )
    expect(wrapper.get<HTMLInputElement>('input[readonly]').element.value).toBe('stored-key')
    expect(new FormData(form).get('api_key')).toBe('')
    await wrapper.get('[name=api_base]').setValue('https://new.test')
    expect(wrapper.find('input[readonly]').exists()).toBe(false)
    expect(wrapper.get('[role=note]').text()).toContain('新地址不会沿用')
    wrapper.unmount()
  })
  it('输入新密钥时撤销查看，迟到的明文不会替换输入', async () => {
    const pending = Promise.withResolvers<{ value: string }>()
    vi.mocked(modelsApi.reveal).mockReturnValueOnce(pending.promise)
    const { wrapper } = editor(false, true)
    const button = wrapper.get('.password-toggle')
    await button.trigger('click')
    const key = wrapper.get<HTMLInputElement>('[name=api_key]')
    await key.setValue('replacement')
    expect(vi.mocked(modelsApi.reveal).mock.calls[0][2].aborted).toBe(true)
    pending.resolve({ value: 'old-key' })
    await flushPromises()
    expect(wrapper.find('input[readonly]').exists()).toBe(false)
    await button.trigger('click')
    expect(key.element.type).toBe('text')
    expect(key.element.value).toBe('replacement')
    expect(modelsApi.reveal).toHaveBeenCalledTimes(1)
    wrapper.unmount()
  })
  it('切换类型清除密码并撤销旧草稿，迟到的验证结果直接丢弃', async () => {
    const pending = Promise.withResolvers<{ ok: boolean; message: string }>()
    vi.mocked(modelsApi.verify).mockReturnValueOnce(pending.promise)
    const { wrapper } = editor(true)
    const type = wrapper.get('[name=provider_type]')
    await type.setValue('sample')
    await wrapper.get('[name=field_password]').setValue('test-only')
    await wrapper
      .findAll('button')
      .find((node) => node.text() === '验证账号')!
      .trigger('click')
    const [, body, signal] = vi.mocked(modelsApi.verify).mock.calls[0]
    expect(body.secrets).toEqual({ password: 'test-only' })
    await type.setValue('openai')
    expect(signal?.aborted).toBe(true)
    expect(modelsApi.cancel).toHaveBeenCalledWith('/models/cancel', body.draft_id)
    expect((wrapper.get('[name=api_key]').element as HTMLInputElement).value).toBe('')
    pending.resolve({ ok: true, message: '旧账号通过' })
    await flushPromises()
    expect(wrapper.text()).not.toContain('旧账号通过')
    wrapper.unmount()
  })
  it('目录收窄思考选项后允许用户将原设置改为不设置', async () => {
    vi.mocked(modelsApi.discover).mockResolvedValueOnce({
      fetched_models: ['model-a'],
      model_details: [{ id: 'model-a', reasoning_efforts: [] }],
    })
    const { wrapper } = editor()
    await wrapper.get('[data-fetch-models]').trigger('click')
    await flushPromises()
    await wrapper
      .findAll('button')
      .find((node) => node.text() === '加入当前清单')!
      .trigger('click')
    const select = wrapper.get('[data-model-reasoning-effort]')
    expect(select.text()).toContain('high（不支持）')
    expect(select.attributes('disabled')).toBeUndefined()
    await select.setValue('')
    expect(select.attributes('disabled')).toBeDefined()
    expect(select.text()).not.toContain('high')
    wrapper.unmount()
  })
  it('旧的拉取结束时保留新请求的加载状态', async () => {
    const old = Promise.withResolvers<{ fetched_models: string[] }>()
    const next = Promise.withResolvers<{ fetched_models: string[] }>()
    vi.mocked(modelsApi.discover).mockReturnValueOnce(old.promise).mockReturnValueOnce(next.promise)
    const { form, wrapper } = editor()
    const fetch = wrapper.get('[data-fetch-models]')
    await fetch.trigger('click')
    const key = form.querySelector<HTMLInputElement>('[name=api_key]')!
    key.value = 'next'
    key.dispatchEvent(new Event('input', { bubbles: true }))
    await flushPromises()
    await fetch.trigger('click')
    old.resolve({ fetched_models: ['old'] })
    await flushPromises()
    expect(fetch.attributes('disabled')).toBeDefined()
    expect(wrapper.get('dialog').attributes('open')).toBeUndefined()
    next.resolve({ fetched_models: ['current'] })
    await flushPromises()
    expect(wrapper.get('dialog').text()).toContain('current')
    expect(fetch.attributes('disabled')).toBeUndefined()
    wrapper.unmount()
  })
  it('修改模型立即清除测试结果，迟到的响应不会解除下一次测试的加载状态', async () => {
    const old = Promise.withResolvers<{ ok: boolean; message: string }>()
    const next = Promise.withResolvers<{ ok: boolean; message: string }>()
    vi.mocked(modelsApi.test).mockReturnValueOnce(old.promise).mockReturnValueOnce(next.promise)
    const { form, wrapper } = editor()
    const check = wrapper.findAll('button').find((button) => button.text() === '测试')!
    await check.trigger('click')
    await wrapper.get('[data-model-name]').setValue('model-b')
    expect(vi.mocked(modelsApi.test).mock.calls[0][2]!.aborted).toBe(true)
    expect(wrapper.find('.ui-model-result').exists()).toBe(false)
    await check.trigger('click')
    old.resolve({ ok: true, message: '旧模型' })
    await flushPromises()
    expect(check.attributes('disabled')).toBeDefined()
    expect(wrapper.text()).not.toContain('旧模型')
    next.resolve({ ok: true, message: '新模型' })
    await flushPromises()
    expect(wrapper.text()).toContain('新模型')
    form
      .querySelector<HTMLInputElement>('[name=api_base]')!
      .dispatchEvent(new Event('input', { bubbles: true }))
    await flushPromises()
    expect(wrapper.find('.ui-model-result').exists()).toBe(false)
    wrapper.unmount()
  })
  it('调整思考选项、移除和整理仅保留当前配置的测试', async () => {
    vi.mocked(modelsApi.test).mockReturnValue(new Promise(() => {}))
    const { wrapper } = editor()
    const button = (text: string) => wrapper.findAll('button').find((node) => node.text() === text)!
    await button('测试').trigger('click')
    await wrapper.get('[data-model-reasoning-effort]').setValue('low')
    await button('测试').trigger('click')
    await wrapper.get('[data-model-thinking]').setValue(true)
    await button('测试').trigger('click')
    await button('整理').trigger('click')
    await button('测试').trigger('click')
    await button('移除').trigger('click')
    const calls = vi.mocked(modelsApi.test).mock.calls
    expect(calls).toHaveLength(4)
    expect(calls.every(([, , signal]) => signal?.aborted)).toBe(true)
    expect(wrapper.find('.ui-model-result').exists()).toBe(false)
    await button('整理').trigger('click')
    expect(wrapper.findAll('[data-model-name]')).toHaveLength(1)
    wrapper.unmount()
  })
  it('拉取与测试均发送补全后的地址和本次草稿', async () => {
    vi.mocked(modelsApi.discover).mockResolvedValue({ fetched_models: ['model-a'] })
    vi.mocked(modelsApi.test).mockResolvedValue({ ok: true, message: '测试通过' })
    const { form, wrapper } = editor()
    await wrapper.get('[data-fetch-models]').trigger('click')
    await flushPromises()
    expect(modelsApi.discover).toHaveBeenCalledWith(
      '/models/fetch',
      expect.objectContaining({
        api_base: 'https://example.test/v1/chat/completions',
        secrets: { api_key: 'example-key' },
      }),
      expect.any(AbortSignal),
    )
    form.querySelector<HTMLInputElement>('[name=api_base]')!.value =
      'https://example.test/proxy/v1/'
    await wrapper
      .findAll('button')
      .find((button) => button.text() === '测试')!
      .trigger('click')
    await flushPromises()
    expect(modelsApi.test).toHaveBeenCalledWith(
      '/models/test',
      expect.objectContaining({
        api_base: 'https://example.test/proxy/v1/chat/completions',
        model_name: 'model-a',
        reasoning_effort: 'high',
      }),
      expect.any(AbortSignal),
    )
    wrapper.unmount()
  })
  it('移除组件会取消未完成的模型请求', async () => {
    vi.mocked(modelsApi.discover).mockReturnValue(new Promise(() => {}))
    const { wrapper } = editor()
    await wrapper.get('[data-fetch-models]').trigger('click')
    const signal = vi.mocked(modelsApi.discover).mock.calls[0][2]!
    expect(signal.aborted).toBe(false)
    wrapper.unmount()
    expect(signal.aborted).toBe(true)
  })
  it('连接草稿变化会取消拉取，旧结果不弹出选择框', async () => {
    let resolve!: (value: { fetched_models: string[] }) => void
    vi.mocked(modelsApi.discover).mockReturnValue(
      new Promise((done) => {
        resolve = done
      }),
    )
    const { form, wrapper } = editor()
    await wrapper.get('[data-fetch-models]').trigger('click')
    const input = form.querySelector<HTMLInputElement>('[name=api_base]')!
    input.value = 'https://another.example.test'
    input.dispatchEvent(new Event('input', { bubbles: true }))
    resolve({ fetched_models: ['stale-model'] })
    await flushPromises()
    expect(wrapper.get('dialog').attributes('open')).toBeUndefined()
    expect(wrapper.text()).not.toContain('stale-model')
    wrapper.unmount()
  })
})

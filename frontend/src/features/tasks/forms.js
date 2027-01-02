function syncTaskFormValidity(form) {
  if (!(form instanceof HTMLFormElement) || form.dataset.requireChecks !== 'true') {
    return
  }
  const fileInputs = Array.from(form.querySelectorAll('input[type="file"][required]'))
  const size = fileInputs.reduce(
    (total, input) =>
      total + Array.from(input.files || []).reduce((sum, file) => sum + (file.size || 0), 0),
    0,
  )
  const limit = Number(form.dataset.maxUploadMb)
  fileInputs.forEach((input, index) => {
    const label =
      input.getAttribute?.('aria-label') ||
      input.closest('.form-field')?.querySelector('.field-label')?.textContent.trim() ||
      '文件'
    const tooLarge = index === fileInputs.length - 1 && limit > 0 && size >= limit * 1024 * 1024
    input.setCustomValidity(
      !input.files?.length
        ? `请选择${label}。`
        : tooLarge
          ? `单次上传上限为 ${limit} MB，请移除部分文件或压缩后重试。`
          : '',
    )
  })
  const model = form.querySelector('select[name="model_id"]')
  if (model instanceof HTMLSelectElement) {
    model.setCustomValidity(model.value ? '' : '请先在模型管理中添加模型并保存。')
  }
  const firstCheck = form.querySelector('input[name="checks"]')
  const checkInput = firstCheck || form.querySelector('[data-check-validation]')
  if (checkInput instanceof HTMLInputElement) {
    const message = firstCheck
      ? form.dataset.checkRequiredMessage || '请至少选择一个检查项。'
      : '暂无可用检查项，请联系管理员启用。'
    checkInput.setCustomValidity(form.querySelector('input[name="checks"]:checked') ? '' : message)
  }
}

document.querySelectorAll('form[data-require-checks="true"]').forEach(syncTaskFormValidity)

document.addEventListener('change', (event) => {
  syncTaskFormValidity(event.target.form)
})

document.addEventListener('submit', (event) => {
  const form = event.target
  if (!(form instanceof HTMLFormElement) || form.dataset.requireChecks !== 'true') {
    return
  }
  syncTaskFormValidity(form)
  if (!form.checkValidity()) {
    event.preventDefault()
    form.reportValidity()
  }
})

document.addEventListener('submit', (event) => {
  const form = event.target
  if (!(form instanceof HTMLFormElement) || form.dataset.preventDoubleSubmit !== 'true') {
    return
  }
  if (event.defaultPrevented) {
    return
  }
  if (form.dataset.submitting === 'true') {
    event.preventDefault()
    return
  }

  form.dataset.submitting = 'true'
  form.setAttribute('aria-busy', 'true')

  const progress = form.querySelector('[data-submit-progress]')
  if (progress instanceof HTMLElement) {
    progress.hidden = false
    progress.textContent = form.dataset.submittingMessage || progress.textContent
  }

  form.querySelectorAll('button[type="submit"], input[type="submit"]').forEach((button) => {
    if (button instanceof HTMLButtonElement) {
      const label = button.querySelector?.('[data-submit-label]') || button
      button.dataset.originalText = label.textContent || ''
      label.textContent = form.dataset.submittingLabel || '提交中...'
    } else if (button instanceof HTMLInputElement) {
      button.dataset.originalValue = button.value || ''
      button.value = form.dataset.submittingLabel || '提交中...'
    }
    button.disabled = true
  })
})

function resetDoubleSubmitForm(form) {
  if (!(form instanceof HTMLFormElement) || form.dataset.preventDoubleSubmit !== 'true') {
    return
  }
  delete form.dataset.submitting
  form.removeAttribute('aria-busy')
  const progress = form.querySelector('[data-submit-progress]')
  if (progress instanceof HTMLElement) {
    progress.hidden = true
  }
  form.querySelectorAll('button[type="submit"], input[type="submit"]').forEach((button) => {
    button.disabled = false
    if (button instanceof HTMLButtonElement && 'originalText' in button.dataset) {
      const label = button.querySelector?.('[data-submit-label]') || button
      label.textContent = button.dataset.originalText || ''
      delete button.dataset.originalText
    } else if (button instanceof HTMLInputElement && 'originalValue' in button.dataset) {
      button.value = button.dataset.originalValue || ''
      delete button.dataset.originalValue
    }
  })
}

window.addEventListener('pageshow', () => {
  document
    .querySelectorAll("form[data-prevent-double-submit='true']")
    .forEach(resetDoubleSubmitForm)
})

export { syncTaskFormValidity, resetDoubleSubmitForm }

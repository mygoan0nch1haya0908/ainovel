/* Presentation only: no storage, network calls, or changes to successful controls. */
(() => {
  const make = (tag, className, text) => {
    const node = document.createElement(tag);
    node.className = className;
    if (text) node.textContent = text;
    return node;
  };
  document.querySelectorAll('textarea:not([hidden])').forEach(field => {
    const status = make('p', 'editor-status');
    field.after(status);
    const update = () => {
      const count = Array.from(field.value.replace(/\s/gu, '')).length;
      status.textContent = `${count.toLocaleString()} 字（不含空白） · ${field.readOnly || field.disabled ? '只读内容' : '提交后保存，不自动保存'}`;
    };
    field.addEventListener('input', update);
    update();
  });
  document.querySelectorAll('form').forEach(form => {
    let status;
    form.addEventListener('submit', event => {
      queueMicrotask(() => {
        if (event.defaultPrevented) return;
        form.setAttribute('aria-busy', 'true');
        if (!status) {
          status = make('p', 'submission-status', '正在提交，请等待页面返回。请勿重复操作。');
          status.setAttribute('role', 'status');
          (event.submitter?.parentElement || form).append(status);
        }
      });
    });
    window.addEventListener('pageshow', () => {
      form.removeAttribute('aria-busy');
      status?.remove();
      status = null;
    });
  });

  const form = document.querySelector('form[data-outline-setup]');
  if (form) {
    const panels = [...form.querySelectorAll('[data-writer-panel]')];
    const guide = document.querySelector('.test-guide');
    document.querySelectorAll('main > .progress').forEach(progress => guide?.append(progress));
    // Keep mode selection discoverable in setup; it still uses the original handler.
    panels[panels.length - 1].prepend(form.querySelector('.entry-mode'));
    const shell = make('div', 'writer-layout');
    const nav = make('nav', 'writer-nav');
    nav.setAttribute('aria-label', '创作内容目录');
    nav.append(make('p', 'eyebrow', '你的小说'));
    const editor = make('div', 'writer-editor');
    form.querySelector('.document-title').after(shell);
    shell.append(nav, editor);
    const toggle = make('button', 'secondary directory-toggle', '展开 / 收起创作目录');
    toggle.type = 'button';
    toggle.setAttribute('aria-expanded', 'false');
    nav.id = 'writer-directory';
    toggle.setAttribute('aria-controls', nav.id);
    shell.before(toggle);
    toggle.addEventListener('click', () => {
      const open = shell.classList.toggle('directory-open');
      toggle.setAttribute('aria-expanded', String(open));
    });
    let active = panels[0];
    const buttons = new Map();
    const modeButton = make('button', 'secondary mode-shortcut');
    modeButton.type = 'button';
    shell.before(modeButton);
    modeButton.addEventListener('click', () => select(panels[panels.length - 1], true));
    const available = panel => [...panel.querySelectorAll('input,textarea,select')].some(field => !field.disabled && field.type !== 'hidden');
    const select = (panel, focus = false) => {
      active = panel;
      panels.forEach(item => {
        item.hidden = item !== panel;
        buttons.get(item).setAttribute('aria-current', item === panel ? 'true' : 'false');
      });
      if (focus) panel.querySelector('h2').focus({preventScroll: true});
    };
    panels.forEach((panel, index) => {
      panel.id = `writer-panel-${index}`;
      const heading = make('h2', '', panel.dataset.writerPanel);
      heading.tabIndex = -1;
      heading.id = `writer-heading-${index}`;
      panel.setAttribute('aria-labelledby', heading.id);
      panel.prepend(make('p', 'eyebrow', panel.dataset.eyebrow), heading, make('p', 'editor-intro', panel.dataset.description));
      editor.append(panel);
      panel.querySelectorAll('textarea').forEach(field => {
        if (!field.placeholder) field.placeholder = '在这里写下你的构想…';
      });
      const button = make('button', 'writer-nav-item', panel.dataset.writerPanel);
      button.type = 'button';
      button.setAttribute('aria-label', panel.dataset.writerPanel);
      button.setAttribute('aria-controls', panel.id);
      button.addEventListener('click', () => select(panel, true));
      buttons.set(panel, button);
      nav.append(button);
    });
    const footer = make('div', 'writer-footer');
    const progress = make('span', 'muted');
    const next = make('button', '', '继续完善设定');
    next.type = 'button';
    footer.append(progress, next);
    editor.append(footer);
    const requiredText = () => [...form.querySelectorAll('input[required],textarea[required]')].filter(field => !field.disabled && ['text', 'textarea'].includes(field.type) && field.name !== 'model_name');
    const update = () => {
      modeButton.textContent = `创作模式：${form.querySelector('input[name="setup_mode"]:checked')?.value === 'single_chapter' ? '独立单章测试' : '阶段大纲规划'} · 更改`;
      panels.forEach(panel => {
        const button = buttons.get(panel);
        button.hidden = !available(panel);
        const fields = [...panel.querySelectorAll('textarea[required],input[required]')].filter(field => !field.disabled);
        button.classList.toggle('is-complete', fields.length > 0 && fields.every(field => field.validity.valid && field.value.trim()));
      });
      if (!available(active)) select(panels.find(available));
      const fields = requiredText();
      const done = fields.filter(field => field.value.trim()).length;
      progress.textContent = `${done} / ${fields.length} 项核心内容已填写 · 尚未提交`;
      next.textContent = done === fields.length ? '核对模型并创建任务 →' : '继续完善设定 →';
    };
    next.addEventListener('click', () => {
      const missing = requiredText().find(field => !field.value.trim());
      if (missing) {
        const panel = missing.closest('[data-writer-panel]');
        if (panel) select(panel);
        missing.focus();
      } else select(panels[panels.length - 1], true);
    });
    // Native validation may visit every invalid field. Reveal the first only.
    let revealing = false;
    form.addEventListener('invalid', event => {
      if (revealing) return;
      revealing = true;
      const panel = event.target.closest('[data-writer-panel]');
      if (panel) select(panel);
      for (let parent = event.target.parentElement; parent && parent !== form; parent = parent.parentElement) {
        if (parent.tagName === 'DETAILS') parent.open = true;
      }
      setTimeout(() => { revealing = false; }, 0);
    }, true);
    form.addEventListener('input', update);
    form.addEventListener('change', update);
    select(active);
    update();
  } else {
    // Existing project, planning, review and memory pages retain every section.
    // A table of contents adds orientation without hiding actions or diagnostics.
    const main = document.querySelector('main');
    const headings = [...main.querySelectorAll('h2')];
    if (headings.length > 1) {
      const nav = make('nav', 'page-directory');
      nav.setAttribute('aria-label', '当前页面目录');
      nav.append(make('p', 'eyebrow', '创作工作区'));
      headings.forEach((heading, index) => {
        if (!heading.id) heading.id = `workspace-section-${index}`;
        const link = make('a', '', heading.textContent);
        link.href = `#${heading.id}`;
        link.addEventListener('click', () => {
          for (let parent = heading.parentElement; parent && parent !== main; parent = parent.parentElement) {
            if (parent.tagName === 'DETAILS') parent.open = true;
          }
        });
        nav.append(link);
      });
      main.before(nav);
      document.body.classList.add('has-directory');
    }
  }
})();

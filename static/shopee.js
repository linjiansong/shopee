// Hold a single search result in this tab. Store credentials and photos only in memory.
const prepareShopee = (() => {
  const el = id => document.getElementById('ph-' + id);
  const form = document.getElementById('listing-form');
  const field = name => form.elements.namedItem(name);
  const dialog = el('dialog');
  let shop, file, source, snapshot;
  let version = 0;

  function message(text, error = false) {
    el('status').textContent = text;
    el('status').classList.toggle('error', error);
  }

  async function api(path, body, key) {
    const headers = key ? { Authorization: 'Bearer ' + key } : {};
    const response = await fetch('/api/shopee/' + path, {
      method: body ? 'POST' : 'GET', headers, body, cache: 'no-store',
    });
    const data = await response.json();
    if (!response.ok) throw new Error(typeof data.detail === 'string' ? data.detail : '请检查提交的商品资料。');
    return data;
  }

  function resetShop() {
    shop = null;
    el('shop').textContent = '';
    el('options').hidden = el('options').disabled = true;
    el('attributes').replaceChildren();
    el('preview').disabled = false;
  }
  el('key').oninput = () => {
    version++;
    resetShop();
    el('connect').disabled = el('draft').disabled = false;
    message('');
  };

  el('draft').onclick = async () => {
    if ((field('title').value || field('description').value) && !confirm('用新草稿替换现有标题和描述？')) return;
    const current = ++version;
    const body = new FormData();
    body.set('source', source);
    el('draft').disabled = el('connect').disabled = el('preview').disabled = true;
    el('draft').textContent = '正在生成英文文案…';
    try {
      const draft = await api('draft', body);
      if (current !== version) return;
      field('title').value = draft.title;
      field('description').value = draft.description;
      message('英文文案已生成，请核实品牌、规格和描述。');
    } catch (err) {
      if (current === version) message(err.message, true);
    } finally {
      if (current === version) el('draft').disabled = el('connect').disabled = el('preview').disabled = false;
      el('draft').textContent = '生成英文文案';
    }
  };

  function populate(select, choices, hint) {
    const fragment = document.createDocumentFragment();
    fragment.append(new Option(hint, ''));
    for (const item of choices) fragment.append(new Option(item.name, item.id));
    select.replaceChildren(fragment);
  }

  el('connect').onclick = async () => {
    const key = el('key').value.trim();
    if (!key) return message('请输入 .env 设置的上架口令。', true);
    const current = ++version;
    resetShop();
    el('connect').disabled = el('draft').disabled = el('preview').disabled = true;
    message('正在读取菲律宾店铺、类目和物流…');
    try {
      const body = new FormData();
      body.set('title', field('title').value);
      const data = await api('options', body, key);
      if (current !== version) return;
      shop = data;
      el('shop').textContent = target();
      const recommended = data.recommended || [];
      const suggested = recommended.find(id => data.categories.some(c => c.id === id));
      populate(field('category_id'), data.categories, '选择商品类目');
      populate(field('logistic_id'), data.channels, '选择物流渠道');
      field('logistic_id').onchange();
      el('options').hidden = el('options').disabled = false;
      if (suggested) field('category_id').value = suggested;
      await field('category_id').onchange();
      if (!data.channels.length) message('店铺没有可用物流，请先在卖家中心启用。', true);
    } catch (err) {
      if (current === version) message(err.message, true);
    } finally {
      if (current === version) el('connect').disabled = el('draft').disabled = el('preview').disabled = false;
    }
  };

  field('logistic_id').onchange = () => {
    const channel = shop.channels.find(c => String(c.id) === field('logistic_id').value);
    for (const [key, type] of [['size_id', 'SIZE_SELECTION'], ['shipping_fee', 'CUSTOM_PRICE']]) {
      const input = field(key);
      input.required = channel?.fee_type === type;
      input.disabled = input.parentElement.hidden = !input.required;
      input.value = '';
    }
    populate(field('size_id'), (channel?.sizes || []).map(s => ({ id: s.size_id, name: s.name })), '选择尺寸');
  };

  function attributeInput(attr) {
    const label = document.createElement('label');
    label.append(attr.name || String(attr.attribute_id));
    const choices = attr.attribute_value_list || [];
    const input = document.createElement(choices.length ? 'select' : 'input');
    if (choices.length) populate(input, choices.map(v => ({id: v.value_id, name: v.name})), '请选择');
    input.required = true;
    input.dataset.attr = attr.attribute_id;
    label.append(input);
    const units = attr.attribute_info?.attribute_unit_list || [];
    if (!choices.length && units.length) {
      const unit = document.createElement('select');
      populate(unit, units.map(value => ({name: value, id: value})), '单位');
      unit.required = true;
      label.append(unit);
    }
    return label;
  }

  field('category_id').onchange = async () => {
    const id = field('category_id').value;
    const current = ++version;
    el('attributes').replaceChildren();
    field('brand_id').value = field('brand_name').value = '';
    el('preview').disabled = !id;
    el('draft').disabled = el('connect').disabled = false;
    if (!id) return message('请选择商品类目。');
    el('preview').disabled = el('draft').disabled = el('connect').disabled = true;
    message('正在读取必填属性…');
    try {
      const attributes = await api('attributes/' + id, undefined, el('key').value.trim());
      if (current !== version) return;
      el('attributes').replaceChildren(...attributes.map(attributeInput));
      el('preview').disabled = false;
      message('请核实类目并填写必填属性和物流信息。');
    } catch (err) {
      if (current === version) {
        field('category_id').value = '';
        message(err.message, true);
      }
    } finally {
      if (current === version) el('draft').disabled = el('connect').disabled = false;
    }
  };

  function target() {
    if (!shop) return '本地预览 · 尚未连接店铺';
    const mode = shop.environment === 'production' ? '正式店铺' : '沙箱测试';
    return mode + ' · ' + shop.name + ' · PH ' + shop.shop_id;
  }

  form.onsubmit = event => {
    event.preventDefault();
    const item = Object.fromEntries([...new FormData(form)].filter(([, value]) => value.trim()));
    if (shop && Boolean(item.brand_id) !== Boolean(item.brand_name)) {
      return message('品牌 ID 与品牌原名需要一起填写。', true);
    }
    const rows = [];
    for (const input of form.querySelectorAll('[name]')) {
      if (!item[input.name] || ['title', 'description'].includes(input.name)) continue;
      rows.push(input.parentElement.firstChild.textContent + '  ' + (input.selectedOptions?.[0]?.text || input.value));
    }
    item.attributes = [...el('attributes').querySelectorAll('[data-attr]')].map(input => {
      const unit = input.nextElementSibling?.value;
      const value = input.selectedOptions ? {value_id: Number(input.value)}
        : {value_id: 0, original_value_name: input.value, value_unit: unit};
      rows.push(input.parentElement.firstChild.textContent + '  ' + (input.selectedOptions?.[0]?.text || input.value) + ' ' + (unit || ''));
      return {attribute_id: Number(input.dataset.attr), attribute_value_list: [value]};
    });
    snapshot = {item, shop, file, key: el('key').value.trim()};
    el('target').textContent = target();
    el('name').textContent = item.title;
    el('description').textContent = item.description;
    el('fields').textContent = rows.join('\n');
    el('cover').src = el('image').src;
    el('agreement').hidden = el('publish').hidden = !shop;
    el('confirm').checked = false;
    el('publish').disabled = true;
    const live = shop?.environment === 'production';
    el('publish').classList.toggle('live', live);
    el('publish').textContent = live ? '确认发布到正式店铺' : '提交到沙箱';
    dialog.showModal();
    dialog.scrollTop = 0;
  };

  el('confirm').onchange = () => { el('publish').disabled = !el('confirm').checked; };
  el('back').onclick = () => dialog.close();
  dialog.onclose = () => { snapshot = null; };
  el('publish').onclick = async () => {
    if (!snapshot?.shop || !el('confirm').checked || el('publish').disabled) return;
    const current = ++version;
    const {item, key, file: image, shop: destination} = snapshot;
    el('publish').disabled = el('back').disabled = el('confirm').disabled = true;
    dialog.oncancel = event => event.preventDefault();
    el('publish').textContent = '正在提交…';
    const body = new FormData();
    body.set('file', image);
    body.set('product', JSON.stringify(item));
    body.set('environment', destination.environment);
    body.set('shop_id', destination.shop_id);
    body.set('confirmed', 'yes');
    try {
      const result = await api('publish', body, key);
      if (current !== version) return;
      message(target() + ' 已提交商品，编号 ' + result.item_id + '。上架状态请在卖家中心核实。');
      if (result.url) {
        const link = document.createElement('a');
        link.href = result.url;
        link.textContent = '查看商品';
        link.target = '_blank';
        link.rel = 'noopener noreferrer';
        el('status').append(link);
      }
      el('key').value = '';
      resetShop();
    } catch (err) {
      message(err.message + ' 如遇网络中断，请先在卖家中心核对 SKU。', true);
    } finally {
      el('confirm').disabled = el('back').disabled = false;
      dialog.oncancel = null;
      dialog.close();
      el('status').scrollIntoView({block: 'nearest'});
    }
  };

  return (result, image) => {
    version++;
    form.reset();
    resetShop();
    document.getElementById('shopee').open = false;
    el('connect').disabled = el('draft').disabled = false;
    file = image;
    el('image').src = document.getElementById('preview').src;
    el('checks').textContent = result.listing?.checks?.length ? '待核实 · ' + result.listing.checks.join('，') : '';
    source = JSON.stringify({product: result.product, features: result.visual_features, listing: result.listing});
    message('');
  };
})();

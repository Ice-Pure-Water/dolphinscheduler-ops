// Upload a new FILE resource and verify its content without returning file data.
import { open } from 'node:fs/promises';
import { createHash } from 'node:crypto';
import { basename } from 'node:path';
import { shouldApply } from './ds_lifecycle.mjs';

const limit = 10 * 1024 * 1024;

async function readLocal(path) {
  const file = await open(path, 'r');
  try {
    const info = await file.stat();
    if (!info.isFile() || info.size < 1 || info.size > limit) throw new Error('Expected a file of 1 byte to 10 MiB');
    const bytes = Buffer.alloc(info.size + 1);
    let offset = 0;
    while (offset < bytes.length) {
      const {bytesRead} = await file.read(bytes, offset, bytes.length - offset);
      if (!bytesRead) break;
      offset += bytesRead;
    }
    if (offset !== info.size) throw new Error('Local file size changed during read');
    return bytes.subarray(0, offset);
  } finally {
    await file.close();
  }
}

export async function uploadResource(opts, api) {
  const {base, token, fetchDs, request, assertOp} = api;
  const configured = process.env.DS_DEFAULT_UPLOAD_DIR?.replace(/\/+$/, '');
  if (!configured) throw new Error('No default upload directory; initialize or refresh the configuration');
  assertOp('/resources/base-dir', 'get', 'queryResourceBaseDir');
  assertOp('/resources/list', 'get', 'queryResourceList');
  assertOp('/resources', 'post', 'createResource');
  assertOp('/resources/download', 'get', 'downloadResource');
  const discovered = await request('GET', '/resources/base-dir', {type: 'FILE'});
  const root = typeof discovered === 'string' ? discovered.replace(/\/+$/, '') : '';
  if (!root || !(configured === root || configured.startsWith(root + '/')) ||
      /[?#%\\\s]/.test(configured) || configured.split('/').some(part => part === '..' || part === '.')) {
    throw new Error('Configured upload directory must be within the verified DS FILE root');
  }
  if (!opts.file) throw new Error('--file is required');
  const name = basename(opts.file);
  if (!/^[A-Za-z0-9_][A-Za-z0-9._-]{0,127}$/.test(name)) throw new Error('Invalid resource file name');
  const path = configured + '/' + name;
  const find = async () => {
    const rows = await request('GET', '/resources/list', {type: 'FILE', fullName: configured + '/'});
    if (!Array.isArray(rows) || rows.some(item => typeof item?.fullName !== 'string')) {
      throw new Error('Unexpected resource listing response');
    }
    return rows.filter(item => item.fullName === path || item.fullName === path + '/');
  };
  if ((await find()).length) throw new Error('A resource already exists at the target path');
  const contents = await readLocal(opts.file);
  const sha256 = createHash('sha256').update(contents).digest('hex');
  const plan = {resource: path, bytes: contents.length, sha256};
  if (!shouldApply(opts, plan)) return;

  const endpoint = base.replace(/\/+$/, '');
  const form = new FormData();
  form.set('type', 'FILE');
  form.set('name', name);
  form.set('currentDir', configured + '/');
  form.set('file', new Blob([contents]), name);
  const uploaded = await fetchDs(endpoint + '/resources', {
    method: 'POST', headers: {token}, body: form,
  });
  let result;
  try {
    result = await uploaded.json();
  } catch {
    throw new Error('Upload response was unreadable; inspect the target before retrying');
  }
  if (!uploaded.ok || result?.code !== 0) throw new Error('Upload failed; inspect the target before retrying');
  if ((await find()).length !== 1) throw new Error('Upload accepted but resource path readback failed');
  const query = new URLSearchParams({fullName: path});
  const downloaded = await fetchDs(endpoint + '/resources/download?' + query, {headers: {token}});
  if (!downloaded.ok || !downloaded.body) throw new Error('Upload accepted but checksum readback failed');
  const reader = downloaded.body.getReader();
  const hash = createHash('sha256');
  let bytes = 0;
  try {
    for (;;) {
      const {done, value} = await reader.read();
      if (done) break;
      bytes += value.length;
      if (bytes > contents.length) throw new Error('Uploaded file size does not match');
      hash.update(value);
    }
  } finally {
    await reader.cancel();
  }
  if (bytes !== contents.length || hash.digest('hex') !== sha256) throw new Error('Uploaded file checksum does not match');
  console.log(JSON.stringify({verified: true, ...plan}));
}

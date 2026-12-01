"use strict";

// The compound container and the main Word text stream follow MS-CFB and MS-DOC.
const legacyWordUtf16 = new TextDecoder("utf-16le",{fatal:true,ignoreBOM:true});
const legacyWordAnsi = new TextDecoder("windows-1252");
const legacyChainEnd = 0xfffffffe;
const legacyFreeSector = 0xffffffff;
const legacyStreamLimit = 64*1024*1024;

function isCompoundWordFile(buffer) {
  if (buffer.byteLength<8) return false;
  const header = new DataView(buffer);
  return header.getUint32(0,true)===0xe011cfd0 && header.getUint32(4,true)===0xe11ab1a1;
}

function readCompoundWordStreams(buffer) {
  const header = new DataView(buffer);
  const valid = test=>requirePackage(test,"旧版 Word 文件的内部目录无效。请用 Word 打开并重新保存。");
  valid(isCompoundWordFile(buffer) && buffer.byteLength>=512);
  const major = header.getUint16(26,true), shift = header.getUint16(30,true);
  valid(((major===3 && shift===9) || (major===4 && shift===12)) && header.getUint16(28,true)===0xfffe &&
    header.getUint16(32,true)===6 && header.getUint32(56,true)===4096);
  const size = 2**shift;
  const capacity = buffer.byteLength/size-1;
  valid(Number.isInteger(capacity) && capacity>=1);
  const isSector = id=>id<capacity;
  function sector(id) {
    valid(isSector(id));
    return new Uint8Array(buffer,(id+1)*size,size);
  }
  const entriesPerSector = size/4;
  const fatCount = header.getUint32(44,true), difatCount = header.getUint32(72,true);
  valid(fatCount>0 && fatCount<=capacity && difatCount<=capacity);
  const fatSectors = [];
  function addFat(id) {
    if (id===legacyFreeSector) return;
    valid(isSector(id) && fatSectors.length<fatCount);
    fatSectors.push(id);
  }
  for (let i=0;i<109;i++) addFat(header.getUint32(76+i*4,true));
  let difat = header.getUint32(68,true);
  const visited = new Set();
  for (let i=0;i<difatCount;i++) {
    valid(isSector(difat) && !visited.has(difat));
    visited.add(difat);
    const info = new DataView(buffer,(difat+1)*size,size);
    for (let j=0;j<entriesPerSector-1;j++) addFat(info.getUint32(j*4,true));
    difat = info.getUint32(size-4,true);
  }
  valid(fatSectors.length===fatCount && new Set(fatSectors).size===fatCount &&
    (!difatCount || difat===legacyChainEnd));
  const fatViews = fatSectors.map(id=>new DataView(buffer,(id+1)*size,size));
  const fatNext = id=>{
    const page = fatViews[Math.floor(id/entriesPerSector)];
    valid(page);
    return page.getUint32((id%entriesPerSector)*4,true);
  };
  function chain(first,count,limit,next) {
    const ids = [], seen = new Set();
    for (let id=first;id!==legacyChainEnd;id=next(id)) {
      valid(id<limit && !seen.has(id) && (count===null || ids.length<count));
      seen.add(id);
      ids.push(id);
    }
    valid(count===null || ids.length===count);
    return ids;
  }
  function collect(ids,length,partSize,getPart) {
    valid(length<=legacyStreamLimit);
    const result = new Uint8Array(length);
    for (const [i,id] of ids.entries()) {
      const offset = i*partSize;
      result.set(getPart(id).subarray(0,Math.min(partSize,length-offset)),offset);
    }
    return result;
  }
  function largeStream(first,length) {
    valid(length<=legacyStreamLimit);
    const ids = chain(first,Math.ceil(length/size),capacity,fatNext);
    return collect(ids,length,size,sector);
  }
  const directoryCount = major===4 ? header.getUint32(40,true) : null;
  const directoryIds = chain(header.getUint32(48,true),directoryCount,capacity,fatNext);
  const directory = collect(directoryIds,directoryIds.length*size,size,sector);
  const info = new DataView(directory.buffer);
  function entry(id) {
    const base = id*128;
    valid(base+128<=directory.length && (major===3 || info.getUint32(base+124,true)===0));
    const nameSize = info.getUint16(base+64,true);
    valid(nameSize>=2 && nameSize<=64 && nameSize%2===0 && info.getUint16(base+nameSize-2,true)===0);
    return {name:legacyWordUtf16.decode(directory.subarray(base,base+nameSize-2)).toLowerCase(),
      type:info.getUint8(base+66),left:info.getUint32(base+68,true),right:info.getUint32(base+72,true),
      child:info.getUint32(base+76,true),first:info.getUint32(base+116,true),length:info.getUint32(base+120,true)};
  }
  const root = entry(0);
  valid(root.type===5);
  const streams = new Map(), pending = [root.child], traversed = new Set();
  while (pending.length) {
    const id = pending.pop();
    if (id===legacyFreeSector) continue;
    valid(!traversed.has(id));
    traversed.add(id);
    const item = entry(id);
    pending.push(item.left,item.right);
    if (item.type!==2) continue;
    valid(!streams.has(item.name));
    streams.set(item.name,item);
  }
  let miniStream, miniFat;
  return {
    has:name=>streams.has(name),
    read(name) {
      const item = streams.get(name);
      valid(item);
      if (item.length>=4096) return largeStream(item.first,item.length);
      if (!item.length) return new Uint8Array(0);
      if (!miniFat) {
        miniStream = largeStream(root.first,root.length);
        const length = header.getUint32(64,true)*size;
        miniFat = new DataView(largeStream(header.getUint32(60,true),length).buffer);
      }
      const limit = Math.min(Math.floor(miniStream.length/64),miniFat.byteLength/4);
      const ids = chain(item.first,Math.ceil(item.length/64),limit,id=>miniFat.getUint32(id*4,true));
      return collect(ids,item.length,64,id=>miniStream.subarray(id*64,id*64+64));
    }
  };
}

function readLegacyWord(buffer) {
  const streams = readCompoundWordStreams(buffer);
  const convert = "请用 Word 或 WPS 另存为同主文件名的 .docx，标注集里的 .doc 名称可以保留。";
  requirePackage(!streams.has("encryptioninfo"),"Word 文件已加密。请在 Word 或 WPS 中解除密码后再上传。");
  requirePackage(streams.has("worddocument"),"文件不是可读取的旧版 Word 文档。"+convert);
  const bytes = streams.read("worddocument"), word = new DataView(bytes.buffer);
  const valid = test=>requirePackage(test,"旧版 Word 文件的正文结构无效。"+convert);
  requirePackage(bytes.length>=34 && word.getUint16(0,true)===0xa5ec && word.getUint16(2,true)>=0xc1,
    "该文件的旧版 Word 格式无法直接读取。"+convert);
  const flags = word.getUint16(10,true);
  requirePackage(!(flags&0x8100),"Word 文件已加密。请在 Word 或 WPS 中解除密码后再上传。");
  const table = streams.read(flags&0x0200 ? "1table" : "0table");
  const cslw = 34+word.getUint16(32,true)*2;
  valid(cslw+18<=bytes.length && word.getUint16(cslw,true)>=4);
  const ccpText = word.getUint32(cslw+14,true);
  const rgFc = cslw+2+word.getUint16(cslw,true)*4;
  valid(rgFc+2<=bytes.length);
  const pairCount = word.getUint16(rgFc,true), pairs = rgFc+2;
  valid(pairCount>=93 && pairs+pairCount*8<=bytes.length && ccpText>0 && ccpText<=legacyStreamLimit);
  const atPair = i=>pairs+i*8;
  const tableView = new DataView(table.buffer);
  requirePackage(!word.getUint32(atPair(51)+4,true),"此旧版 Word 含修订标记。"+convert);
  const clx = word.getUint32(atPair(33),true), clxEnd = clx+word.getUint32(atPair(33)+4,true);
  valid(clxEnd<=table.length && clx+5<=clxEnd);
  let pcd = clx;
  while (pcd+3<=clxEnd && table[pcd]===1) pcd += 3+tableView.getUint16(pcd+1,true);
  valid(pcd+5<=clxEnd && table[pcd]===2);
  const pieceBytes = tableView.getUint32(pcd+1,true);
  pcd += 5;
  valid(pieceBytes>=16 && (pieceBytes-4)%12===0 && pcd+pieceBytes===clxEnd);
  const count = (pieceBytes-4)/12, pieces = pcd+(count+1)*4;
  valid(tableView.getUint32(pcd,true)===0 && tableView.getUint32(pcd+count*4,true)>=ccpText);
  const parts = [];
  let cp = 0;
  for (let i=0;i<count && cp<ccpText;i++) {
    const next = tableView.getUint32(pcd+(i+1)*4,true);
    const position = tableView.getUint32(pieces+i*8+2,true);
    const compressed = (position&0x40000000)!==0, width = compressed ? 1 : 2;
    const start = (position&0x3fffffff)/(compressed ? 2 : 1);
    const end = start+(Math.min(next,ccpText)-cp)*width;
    valid(!(position&0x80000000) && Number.isInteger(start) && next>=cp && end<=bytes.length);
    parts.push((compressed ? legacyWordAnsi : legacyWordUtf16).decode(bytes.subarray(start,end)));
    cp = next;
  }
  const text = parts.join("");
  valid(text.length===ccpText);
  requirePackage(!text.includes("\x07"),"此旧版 Word 含表格。"+convert);
  // PlfLfo stores list formatting separate from the binary body text.
  if (word.getUint32(atPair(74)+4,true)) {
    const list = word.getUint32(atPair(74),true);
    valid(list+4<=table.length);
    requirePackage(!tableView.getUint32(list,true),"此旧版 Word 含编号样式，需要保留编号排版。"+convert);
  }
  const clean = [];
  const fields = [];
  let hidden = 0, cursor = 0;
  // Keep displayed field results, without including Word's field instructions.
  for (const {0:char,index} of text.matchAll(/[\x13-\x15]/g)) {
    if (!hidden) clean.push(text.slice(cursor,index));
    cursor = index+1;
    if (char==="\x13") {
      fields.push(false);
      hidden++;
    } else if (char==="\x14") {
      valid(fields.length && !fields.at(-1));
      fields[fields.length-1] = true;
      hidden--;
    } else {
      valid(fields.length);
      if (!fields.pop()) hidden--;
    }
  }
  valid(!fields.length);
  clean.push(text.slice(cursor));
  const blocks = clean.join("").replace(/\x1e/g,"\u2011").replace(/[\v\x0e]/g,"\n")
    .replace(/[\x00-\x08\x0f-\x1f]/g,"").split(/[\r\f]/).filter(part=>part.trim())
    .map(text=>({kind:"paragraph",text}));
  requirePackage(blocks.length,"未找到可读取的旧版 Word 正文。"+convert);
  return blocks;
}

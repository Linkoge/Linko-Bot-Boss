'use strict';
// Instance UI language (English / Georgian).
// All Georgian text lives in KA below: exact English string -> Georgian. The walker translates text nodes and the
// title/aria-label/placeholder attributes of the whole page (not chat messages) and keeps the English original so
// switching back restores it. Per profile: the choice is kept in this browser's localStorage.
const LANGUAGE_KEY='linko-language';
const KA={
  "Harness menu":"ჰარნესის მენიუ","Chat menu":"ჩატის მენიუ","Model picker":"მოდელის არჩევა","Manage projects":"პროექტების მართვა","Parked chat":"სხვა ჩატი","New activity":"ახალი აქტივობა","Projects":"პროექტები","Machines":"მანქანები","This chat:":"ეს ჩატი:","Unknown":"უცნობია","Screenshot viewer":"ეკრანის სურათი","Usage dashboard":"გამოყენების დაფა","about":"დაახლოებით","tokens":"ტოკენი",
  'Chats':'ჩატები','Search chats':'ჩატების ძიება','Search chats…':'ჩატების ძიება…','Settings':'პარამეტრები',
  'Start a new chat':'ახალი ჩატის დაწყება','+ New':'+ ახალი','Conversation':'საუბარი','Search in chat':'ძიება ჩატში',
  'All':'ყველა','◈ All':'◈ ყველა','All projects':'ყველა პროექტი','To-Do':'გასაკეთებელი','Ideas':'იდეები','One by one':'რიგრიგობით','Tasks':'ამოცანები','Memory':'მეხსიერება',
  'Add To-Do':'გასაკეთებლის დამატება','Add idea':'იდეის დამატება','Delete selected':'მონიშნულის წაშლა','Start':'დაწყება',
  'Move to To-Do':'გასაკეთებელში გადატანა','Move to Ideas':'იდეებში გადატანა','Running now':'ახლა სრულდება','Up next':'შემდეგი რიგში',
  'Running tasks':'მიმდინარე ამოცანები','Working':'მუშაობს','Starting':'იწყება','Running checks':'მოწმდება','Merging':'ერთიანდება',
  'Stop':'შეჩერება','Stop which job?':'რომელი სამუშაო შეჩერდეს?',
  'Finished changes stay in place.':'დასრულებული ცვლილებები რჩება.',
  'Stopping…':'ჩერდება…','Stopping after this step:':'შეჩერდება ამ ნაბიჯის შემდეგ:',
  'Stopping this job':'სამუშაო ჩერდება','Nothing new of this job starts.':'ამ სამუშაოდან ახალი აღარაფერი დაიწყება.','Stopped':'შეჩერდა',
  'Finished before the stop':'დასრულდა შეჩერებამდე','This job finished first':'სამუშაო უკვე დასრულდა',
  'It reached its own end before the stop.':'ის შეჩერებამდე თვითონ დასრულდა.','Could not be stopped':'ვერ შეჩერდა',
  'Still running:':'ჯერ კიდევ მუშაობს:','Part of it is still running':'მისი ნაწილი ჯერ კიდევ მუშაობს',
  'It is checked again every minute.':'ყოველ წუთს ხელახლა მოწმდება.','No longer running':'აღარ სრულდება',
  'This job has already ended.':'ეს სამუშაო უკვე დასრულებულია.','This job cannot be stopped now':'ამ სამუშაოს შეჩერება ახლა შეუძლებელია',
  'Nothing is running or waiting any more.':'აღარაფერი სრულდება და აღარაფერია რიგში.','Stop anyway':'მაინც შეჩერება','Stop anyway?':'მაინც შეჩერდეს?',
  'Keep waiting':'დალოდება',
  'Stopping in the middle of this step may leave the machine broken or unreachable.':'ამ ნაბიჯის შუაში შეჩერებამ შეიძლება კომპიუტერი დააზიანოს ან მიუწვდომელი გახადოს.',
  'under a minute':'წუთზე ნაკლები','h':'სთ','min':'წთ','Thinking':'ფიქრობს','Running a command':'სრულდება ბრძანება','Editing files':'იცვლება ფაილები',
  'Reading files':'იკითხება ფაილები','Searching the web':'ეძებს ინტერნეტში','Using a tool':'იყენებს ხელსაწყოს',
  'Changing a disk or file system':'იცვლება დისკი ან ფაილური სისტემა','Changing a database':'იცვლება მონაცემთა ბაზა',
  'Changing the firewall or network':'იცვლება ქსელი ან ფაირვოლი','Installing packages':'ინსტალირდება პაკეტები','Deploying':'ვრცელდება',
  'Waiting for your answer':'ელოდება თქვენს პასუხს','Waiting to retry':'ელოდება ხელახლა ცდას','Reporting result':'შედეგი გადაეცემა ჩატს',
  'No update for a while. What is shown here may be out of date.':'დიდი ხანია განახლება არ მოსულა. ნაჩვენები შეიძლება მოძველებული იყოს.',
  'Nothing running or scheduled.':'არაფერი სრულდება და არაფერია რიგში.','Running':'სრულდება','Next':'შემდეგი','Queued':'რიგშია',
  'Schedule':'დაგეგმვა','Reschedule':'გადაგეგმვა','Start now':'ახლავე დაწყება','Scheduled':'დაგეგმილია','Start in':'დაწყება ამდენ ხანში',
  'Start at':'დაწყება ამ დროს','Hours':'საათი','Minutes':'წუთი','Time':'დრო','Date':'თარიღი','Quick choices':'სწრაფი არჩევანი',
  'Held':'შეჩერებულია','Waiting':'ელოდება','Hold':'შეჩერება','Release':'გაშვება','Description':'აღწერა',
  'What the agent is doing':'რას აკეთებს აგენტი','No output yet.':'შედეგი ჯერ არ არის.',
  'Chat controls':'ჩატის მართვა','Chat history actions':'ჩატის ისტორიის მოქმედებები','Clear this chat':'ჩატის გასუფთავება',
  'Clear':'გასუფთავება','Archive all':'მთლიანის დაარქივება','Copy 5':'ბოლო 5-ის კოპირება','Copy all':'ყველაფრის კოპირება',
  'Archive':'დაარქივება','Keep last 10 messages':'ბოლო 10 შეტყობინების დატოვება','Keep last 20 messages':'ბოლო 20 შეტყობინების დატოვება',
  'Archive: keep the latest 10 messages':'დაარქივება: ბოლო 10 შეტყობინება რჩება','Archive: keep the latest 20 messages':'დაარქივება: ბოლო 20 შეტყობინება რჩება',
  'Compact: keep the latest 10 messages':'შეკუმშვა: ბოლო 10 შეტყობინება რჩება','Compact: keep the latest 20 messages':'შეკუმშვა: ბოლო 20 შეტყობინება რჩება',
  'Archive earlier messages?':'დაარქივდეს ადრინდელი შეტყობინებები?','Archive earlier':'ადრინდელის დაარქივება',
  'Compact':'შეკუმშვა','Wiki':'ვიკი','Add to Wiki':'ვიკიში დამატება',
  'Context':'კონტექსტი','Full':'სრული','Conversation context':'საუბრის კონტექსტი',
  'Full conversation context':'სრული საუბრის კონტექსტი',
  'Context: last 10 messages':'კონტექსტი: ბოლო 10 შეტყობინება',
  'Context: last 20 messages':'კონტექსტი: ბოლო 20 შეტყობინება',
  'Context: last 30 messages':'კონტექსტი: ბოლო 30 შეტყობინება',
  'Conversation context could not be saved.':'საუბრის კონტექსტის შენახვა ვერ მოხერხდა.',
  'AI messages':'AI შეტყობინებები','Show more':'მეტის ჩვენება','Show less':'ნაკლების ჩვენება',
  'Also update the Wiki when compacting':'შეკუმშვისას ვიკის განახლებაც',
  'Update the project Wiki from this chat in the background; the chat stays as it is':'პროექტის ვიკის განახლება ამ ჩატიდან ფონურ რეჟიმში; ჩატი უცვლელი რჩება',
  'Undo':'უკან დაბრუნება','This page is archived.':'ეს გვერდი დაარქივებულია.',
  'Updating the Wiki in the background…':'ვიკი ფონურ რეჟიმში ახლდება…',
  'A Wiki update is already running for this project.':'ამ პროექტის ვიკის განახლება უკვე მიმდინარეობს.',
  'A Wiki update is already running for this project. The newer messages follow right after it.':'ამ პროექტის ვიკის განახლება უკვე მიმდინარეობს. ახალი შეტყობინებები მის შემდეგ დამუშავდება.',
  'The Wiki belongs to a project. Open a project chat to use it.':'ვიკი პროექტს ეკუთვნის. გამოსაყენებლად გახსენით პროექტის ჩატი.',
  'The Wiki is not available to the Browser harness.':'ვიკი Browser რეჟიმში მიუწვდომელია.',
  'Copy the latest five messages':'ბოლო ხუთი შეტყობინების კოპირება','Copy the whole chat, including earlier messages':'მთელი ჩატის კოპირება ადრინდელი შეტყობინებებითურთ',
  'Restore Trash':'კალათის აღდგენა','Empty Trash':'კალათის დაცლა','Cleared chat trash':'გასუფთავებული ჩატის კალათა',
  'Use Opus for the next message':'Opus-ის გამოყენება შემდეგი შეტყობინებისთვის',
  'Opus needs Claude as the selected provider':'Opus-ისთვის არჩეული პროვაიდერი უნდა იყოს Claude',
  'Sent with Opus':'გაგზავნილია Opus-ით',
  'Humanizer':'ჰიუმანაიზერი','Message Bot Boss':'მისწერეთ Bot Boss-ს','Send message':'შეტყობინების გაგზავნა','Stop reply':'პასუხის შეჩერება',
  'Attach file or photo':'ფაილის ან ფოტოს მიმაგრება','Select files or photos':'აირჩიეთ ფაილები ან ფოტოები','Record microphone':'მიკროფონის ჩაწერა',
  'Draft attachments':'მიმაგრებული ფაილები','Message controls':'შეტყობინების მართვა','Retry':'თავიდან ცდა','Download':'ჩამოტვირთვა',
  'Upload':'ატვირთვა','Discard':'გაუქმება','Discard recording':'ჩანაწერის გაუქმება','Upload audio file instead of recording':'ჩანაწერის ნაცვლად აუდიოფაილის ატვირთვა',
  'Dismiss notification':'შეტყობინების დახურვა','Dismiss compaction notice':'შეტყობინების დახურვა',
  'Search current and archived chats':'მიმდინარე და დაარქივებული ჩატების ძიება','Search current and archived chats…':'მიმდინარე და დაარქივებული ჩატების ძიება…',
  'More chats':'მეტი ჩატი','Read full chat':'მთელი ჩატის წაკითხვა','Load earlier messages':'ადრინდელი შეტყობინებების ჩატვირთვა',
  'Version':'ვერსია','Bot Boss':'Bot Boss','Auto-update from GitHub':'ავტომატური განახლება GitHub-იდან','Update now':'განახლება ახლავე',
  'Language':'ენა','Instructions':'ინსტრუქციები','Apply across projects':'მოქმედებს ყველა პროექტზე','Save':'შენახვა',
  'Session':'სესია','Sign out':'გასვლა','History':'ისტორია','Close':'დახურვა','Edit':'რედაქტირება','Cancel':'გაუქმება',
  'Archive name':'არქივის სახელი','Confirm':'დადასტურება','Delete chat?':'წაიშალოს ჩატი?','Delete':'წაშლა','Rename':'გადარქმევა',
  'Pin':'მიმაგრება','Unpin':'მიმაგრების მოხსნა','Rename chat':'ჩატის გადარქმევა','Chat name':'ჩატის სახელი',
  'Archive all?':'დაარქივდეს მთლიანად?','Clear this chat?':'გასუფთავდეს ეს ჩატი?','Clear chat':'ჩატის გასუფთავება',
  'No chats match.':'ჩატები ვერ მოიძებნა.','No chats yet.':'ჩატები ჯერ არ არის.',
  'Wait until your message is sent, then switch chats.':'დაელოდეთ შეტყობინების გაგზავნას, შემდეგ გადართეთ ჩატი.',
  'Wait until the file finishes uploading, then switch chats.':'დაელოდეთ ფაილის ატვირთვის დასრულებას, შემდეგ გადართეთ ჩატი.',
  'Writing':'წერის სტილი','Style copy — English':'სტილის ნიმუში — ინგლისური','Style copy — Georgian':'სტილის ნიმუში — ქართული',
  'Paste a few paragraphs you wrote yourself, in English and in Georgian. Humanizer writes like them. To use it, attach a document in the chat and ask, for example, "humanize this, typos 0.5%".':
    'ჩასვით რამდენიმე აბზაცი, რომელიც თავად დაწერეთ, ინგლისურად და ქართულად. ჰიუმანაიზერი მათ მსგავსად დაწერს. გამოსაყენებლად მიამაგრეთ დოკუმენტი ჩატში და მოითხოვეთ, მაგალითად: „გააადამიანურე ეს, ბეჭდვითი შეცდომები 0.5%“.',
  'Typos (% of words)':'ბეჭდვითი შეცდომები (სიტყვების %)','Punctuation removed (% of marks)':'წაშლილი პუნქტუაცია (ნიშნების %)',
  'No sample saved.':'ნიმუში არ არის შენახული.','Humanizer settings saved.':'ჰიუმანაიზერის პარამეტრები შენახულია.',
  'Measured':'გაზომილია','sentences':'წინადადება','words per sentence':'სიტყვა წინადადებაში','commas per sentence':'მძიმე წინადადებაში',
  'sentences per paragraph':'წინადადება აბზაცში','per 1000 words':'1000 სიტყვაზე',
  "Humanizer rules":"ჰიუმანაიზერის წესები",
  "Level 1 rewrites your text in your own style, learned from the Style copy samples above.":"დონე 1 გადაწერს თქვენს ტექსტს თქვენსავე სტილში, რომელსაც სწავლობს ზემოთ მოცემული სტილის ნიმუშებიდან.",
  "It never uses long dashes, double dashes or semicolons.":"ის არასოდეს იყენებს გრძელ ტირეებს, ორმაგ ტირეებს და წერტილმძიმეებს.",
  "Level 2 adds one human typo to a small share of words. The kinds and their shares: hitting a neighbouring key instead of the right one 45%; an extra neighbouring key next to the intended one 20%; a missing letter 20%; two adjacent letters swapped 13%; a completely random letter of the word's script 2% (very rare).":"დონე 2 სიტყვების მცირე ნაწილს უმატებს თითო ადამიანურ შეცდომას. სახეობები და მათი წილები: სწორი კლავიშის ნაცვლად მეზობელი კლავიშის დაჭერა 45%; დამატებითი მეზობელი კლავიშის ასო ჩასაწერი ასოს გვერდით 20%; გამოტოვებული ასო 20%; ორი მეზობელი ასოს გადაბმა ადგილების შენაცვლებით 13%; სიტყვის დამწერლობის სრულიად შემთხვევითი ასო 2% (ძალიან იშვიათად).",
  "Neighbouring keys follow the real keyboard layout, for English and for Georgian: keys beside the letter and the nearest keys above and below count fully, the farther diagonal key counts little, and keys farther away are never used.":"მეზობელი კლავიშები რეალურ კლავიატურას მიჰყვება, ინგლისურისთვისაც და ქართულისთვისაც: ასოს გვერდითი და ზემოთ/ქვემოთ უახლოესი კლავიშები სრულად ითვლება, უფრო შორეული დიაგონალური კლავიში ცოტას ნიშნავს, ხოლო უფრო შორეული კლავიშები არასოდეს გამოიყენება.",
  "Punctuation is only ever deleted, never added, and the last mark of a line is kept.":"პუნქტუაცია მხოლოდ იშლება და არასოდეს ემატება; სტრიქონის ბოლო ნიშანი რჩება.",
  "Never touched: numbers, short words (1-2 letters), capitalised words and names, URLs, emails, code, quoted text and tables.":"არასოდეს იცვლება: რიცხვები, მოკლე სიტყვები (1-2 ასო), დიდი ასოთი დაწყებული სიტყვები და სახელები, ბმულები, ელფოსტები, კოდი, ციტატები და ცხრილები.",
  "The typo rate and the punctuation rate can be adjusted.":"შეცდომების და პუნქტუაციის მაჩვენებელი რეგულირდება.",
  "The result is always a new file. Your original is kept.":"შედეგი ყოველთვის ახალი ფაილია. თქვენი ორიგინალი ინახება.",
  "Humanize a file":"ფაილის გაადამიანურება",
  "Script only, no AI. Choose a .txt, .md or .docx file (up to 20 MB). Your original is not changed.":"მხოლოდ სკრიპტი, ხელოვნური ინტელექტის გარეშე. აირჩიეთ .txt, .md ან .docx ფაილი (20 MB-მდე). თქვენი ორიგინალი არ იცვლება.",
  "File":"ფაილი",
  "Humanize":"გაადამიანურება",
  "Humanizing… keep this window open":"მიმდინარეობს გაადამიანურება… დატოვეთ ეს ფანჯარა ღია",
  "typos":"ბეჭდვითი შეცდომა",
  "punctuation marks dropped":"პუნქტუაციის ნიშანი წაშლილია",
  "Choose a file to humanize.":"აირჩიეთ გასაადამიანურებელი ფაილი.",
  "Only .txt, .md and .docx files can be humanized. Convert other formats to one of these first.":"გაადამიანურდება მხოლოდ .txt, .md და .docx ფაილები. სხვა ფორმატები ჯერ გადაიყვანეთ ერთ-ერთ მათგანში.",
  "The file must be at most 20 MB.":"ფაილი არ უნდა აღემატებოდეს 20 MB-ს.",
  "Humanize a file at the top of this sheet runs the script only (level 2, no AI rewrite). For a rewrite in your style, ask in the chat.":"ფაილის გაადამიანურება ამ ფანჯრის თავში მხოლოდ სკრიპტს უშვებს (დონე 2, ხელოვნური ინტელექტით გადაწერის გარეშე). თქვენს სტილში გადასაწერად სთხოვეთ ჩატში.",
};
function currentLanguage(){try{return localStorage.getItem(LANGUAGE_KEY)==='ka'?'ka':'en';}catch{return 'en';}}
let i18nActive=false;
function tr(text){return i18nActive&&currentLanguage()==='ka'?(KA[text]??text):text;}
function trWhole(base){if(/^[0-9]+k? tokens$/.test(base))return base.replace('tokens',KA.tokens);const t=base.trim();if(!t||!(t in KA))return base;return base.replace(t,KA[t]);}
const textRecords=new WeakMap();
const I18N_ATTRS=['title','aria-label','placeholder'];
function i18nSkip(node){return !!node.parentElement?.closest('#messages,#reader-content,#wiki-page-title,#wiki-page-content,textarea,script,style,.message');}
function i18nText(node){
  if(i18nSkip(node))return;
  const rec=textRecords.get(node),base=rec&&node.data===rec.shown?rec.base:node.data;
  const shown=currentLanguage()==='ka'?trWhole(base):base;
  if(shown!==node.data)node.data=shown;
  textRecords.set(node,{base,shown});
}
function i18nAttrs(element){
  if(element.closest?.('#messages,#reader-content,#wiki-page-content'))return;
  const records=element.i18nAttrs||(element.i18nAttrs={});
  for(const name of I18N_ATTRS){
    if(!element.hasAttribute(name))continue;
    const value=element.getAttribute(name),rec=records[name],base=rec&&value===rec.shown?rec.base:value;
    const shown=currentLanguage()==='ka'?trWhole(base):base;
    if(shown!==value)element.setAttribute(name,shown);
    records[name]={base,shown};
  }
}
function i18nWalk(root){
  if(root.nodeType===3){i18nText(root);return;}
  if(root.nodeType!==1)return;
  i18nAttrs(root);
  const walker=document.createTreeWalker(root,NodeFilter.SHOW_TEXT|NodeFilter.SHOW_ELEMENT);
  for(let node=walker.nextNode();node;node=walker.nextNode())node.nodeType===3?i18nText(node):i18nAttrs(node);
}
let i18nObserver=null;
function applyLanguage(){
  document.documentElement.lang=i18nActive&&currentLanguage()==='ka'?'ka':'en';
  i18nWalk(document.body);
  if(typeof writingSettings!=='undefined'&&writingSettings&&typeof renderWritingSettings==='function')renderWritingSettings(writingSettings);
}
function setupInstanceUi(restricted){
  i18nActive=!!restricted;
  if(!restricted)return;
  const select=document.getElementById('language-select');
  select.value=currentLanguage();
  select.onchange=()=>{try{localStorage.setItem(LANGUAGE_KEY,select.value);}catch{}applyLanguage();};
  applyLanguage();
  i18nObserver?.disconnect();
  i18nObserver=new MutationObserver(records=>{
    for(const record of records){
      if(record.type==='childList')record.addedNodes.forEach(i18nWalk);
      else if(record.type==='characterData')i18nText(record.target);
      else i18nAttrs(record.target);
    }
  });
  i18nObserver.observe(document.body,{childList:true,subtree:true,characterData:true,attributes:true,attributeFilter:I18N_ATTRS});
}

/* QDL search results link collector
   Usage: paste in browser DevTools console on a QDL search results page.
   It will gather record URLs (archive/81055/vdc_...) on the current page,
   prefer Arabic paths (/ar/), de-duplicate, print and try to copy to clipboard.
*/

(async () => {
  try {
    const anchors = Array.from(document.querySelectorAll('a[href*="/archive/81055/"]'));
    const urls = anchors
      .map(a => a.href)
      .filter(href => /\/vdc_/i.test(href))
      .map(href => href.replace('/en/', '/ar/'));

    const unique = Array.from(new Set(urls));
    const output = unique.join('\n');

    console.log(`Found ${unique.length} record links on this page.`);
    try {
      await navigator.clipboard.writeText(output);
      console.log('Links copied to clipboard. Paste into scripts/urls.txt');
    } catch (err) {
      console.warn('Clipboard copy failed; printing links below.');
      console.log(output);
    }
  } catch (e) {
    console.error('Collector error:', e);
  }
})();

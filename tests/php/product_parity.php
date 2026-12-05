<?php
// Checks that the derived columns written by the Python build equal what the app's own
// Product class computes from the same payload (app code is only read, never modified).
// php product_parity.php <app/src dir> <mirror.sqlite>
declare(strict_types=1);
set_error_handler(static function (int $n, string $m, string $f, int $l) { throw new ErrorException("$m at $f:$l"); });
[$_, $src, $db] = $argv;
require dirname(__DIR__, 2) . '/integration/MirrorSource.php';
spl_autoload_register(static function (string $c) use ($src): void {
    if (str_starts_with($c, 'Tellidar\\')) {
        $f = $src . '/' . str_replace('\\', '/', substr($c, 9)) . '.php';
        if (is_file($f)) {
            require $f;
        }
    }
});
$pdo = new PDO('sqlite:' . $db, null, null, [PDO::ATTR_ERRMODE => PDO::ERRMODE_EXCEPTION, PDO::ATTR_DEFAULT_FETCH_MODE => PDO::FETCH_ASSOC]);
$checked = 0;
$bad = [];
foreach ($pdo->query('SELECT * FROM off_products') as $r) {
    $raw = Tellidar\Data\MirrorSource::decodePayload($r['payload']);
    $p = new Tellidar\Data\Product($r['barcode'], $r['source'], $raw, (int) $r['fetched_at']);
    $cut = static fn($v, $n) => (!is_string($v) || trim($v) === '') ? null : mb_substr(trim($v), 0, $n);
    $img = $p->imageSmallUrl();
    $expect = [
        'product_name' => $cut($raw['product_name'] ?? null, 255),
        'product_name_ar' => $cut($raw['product_name_ar'] ?? null, 255),
        'product_name_en' => $cut($raw['product_name_en'] ?? null, 255),
        'brands' => $cut($raw['brands'] ?? null, 255),
        'main_category' => $p->mainCategory(),
        'has_ingredients' => $p->hasIngredients() ? 1 : 0,
        'has_nutrition' => $p->hasNutrition() ? 1 : 0,
        'has_image' => $p->hasImage() ? 1 : 0,
        'off_last_modified' => $p->lastModified(),
    ];
    foreach ($expect as $k => $v) {
        $got = $r[$k];
        if (is_int($v)) {
            $got = $got === null ? null : (int) $got;
        }
        if ($got !== $v) {
            $bad[] = [$r['barcode'], $k, $got, $v];
        }
    }
    // The analyzer-facing accessors must work on every payload without warnings.
    // image_url is deliberately empty in the mirror; the expanded payload must give the app the
    // same small image the live API would (…/front_xx.REV.200.jpg).
    if ($img !== null && !str_ends_with($img, '.200.jpg')) {
        $bad[] = [$r['barcode'], 'small_image', $img, '*.200.jpg'];
    }
    if ($r['image_url'] !== null) {
        $bad[] = [$r['barcode'], 'image_url', $r['image_url'], null];
    }
    $p->name('ar'); $p->name('en'); $p->ingredients('ar'); $p->energyKcal(); $p->nova(); $p->offAdditiveCodes();
    $checked++;
}
echo json_encode(['checked' => $checked, 'mismatches' => $bad], JSON_UNESCAPED_UNICODE);

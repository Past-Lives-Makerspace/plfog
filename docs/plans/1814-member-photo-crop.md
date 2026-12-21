# #1814 Members crop and zoom their member photo, and can adjust it later

The issue is the spec: https://github.com/Past-Lives-Makerspace/plfog/issues/1814

## Steps
1. `Member` gains the crop box columns and a cut copy image column, copying `ClassOffering.hero_cropped` and the hero crop box (nullable or `db_default`); one migration.
2. One accessor on `Member` for the photo to show (cut copy, else the original); every surface listed in the issue reads it.
3. `components/image_field.html` gains an opt in square crop using `hero_cropper.js` locked to a 1:1 ratio, posting the box in hidden inputs; `MemberPhotoFormBase` saves the box and cuts with `cut_hero_crop`.
4. Adjust photo reopens the crop on the original with the saved box, without a re-upload.
5. Replace, delete and account deletion clean up both files through `core/files.py`.
6. Specs for every acceptance criterion; screenshots of the crop frame (desktop, phone), an avatar before and after, and Adjust photo.
7. The closing PR deletes this plan.

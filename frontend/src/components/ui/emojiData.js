// A compact bundled emoji list for the icon picker: no network, no library. One line per emoji,
// "emoji name, more words to find it by". Money, shopping, food, home, travel, health, fun, people, nature and a
// few symbols: what an expense tracker names things with.
const RAW = `
💳 credit card, bank card, payment
💵 cash, dollar note, money
💰 money bag, savings, wealth
🪙 coin, change
🏦 bank, building, deposit
🏧 atm, cash machine, withdrawal
💸 money flying away, spending, expense
🤑 money face, rich
📈 chart up, growth, investment, stocks
📉 chart down, loss
💹 chart yen, market
🧾 receipt, bill, invoice
💲 dollar sign, price
💱 currency exchange, forex
🔒 lock, secure, private
🔑 key, access
🛒 shopping cart, groceries, supermarket
🛍️ shopping bags, retail, mall
🏪 convenience store, shop, kirana
🏬 department store, mall
🎁 gift, present, birthday
🎀 ribbon, bow
🧺 basket, laundry, picnic
🥦 broccoli, vegetables, greens
🥕 carrot, vegetable
🍎 apple, fruit
🍌 banana, fruit
🍇 grapes, fruit
🍉 watermelon, fruit
🥭 mango, fruit
🍅 tomato, vegetable
🥔 potato, vegetable
🌽 corn, maize
🥛 milk, dairy, glass
🧀 cheese, dairy
🥚 egg, eggs
🍞 bread, bakery
🥐 croissant, bakery
🍚 rice, bowl
🍜 noodles, ramen, soup
🍝 pasta, spaghetti, italian
🍛 curry, rice, thali
🍲 stew, pot, food
🥘 paella, pan, dish
🍕 pizza, slice
🍔 burger, hamburger, fast food
🍟 fries, chips, fast food
🌭 hot dog
🌮 taco, mexican
🌯 burrito, wrap, roll
🥪 sandwich
🥗 salad, healthy, diet
🍱 bento, lunch box, tiffin
🍣 sushi, japanese
🍤 shrimp, prawn, seafood
🍗 chicken, poultry, meat
🥩 steak, meat
🍖 meat bone, non veg
🐟 fish, seafood
🍳 cooking, fried egg, breakfast
🥞 pancakes, breakfast
🍿 popcorn, movies, snack
🍫 chocolate, candy, sweet
🍬 candy, sweet
🍭 lollipop, sweet
🍩 doughnut, donut, sweet
🍪 cookie, biscuit
🎂 birthday cake, celebration
🍰 cake, dessert, slice
🍦 ice cream, dessert
🍨 ice cream bowl, dessert
☕ coffee, tea, cafe, hot drink
🍵 tea, green tea, chai
🧋 bubble tea, boba, drink
🥤 cup with straw, soft drink, juice
🧃 juice box, drink
🍺 beer, bar, pub
🍻 cheers, beers, party
🍷 wine, glass, drink
🍸 cocktail, bar
🥂 champagne, celebration, toast
🍾 bottle, champagne, party
💧 water, drop, bottle
🍽️ plate, dining, restaurant, cutlery
🥡 takeaway, takeout, delivery box
🛵 scooter, delivery, moped
🚚 truck, delivery, courier
📦 package, parcel, box, order
🏠 house, home, rent
🏡 home with garden, house
🏢 office building, work, company
🏘️ houses, society, apartment
🛏️ bed, bedroom, sleep
🛋️ couch, sofa, furniture
🪑 chair, furniture
🚪 door, entrance
🪟 window
🚿 shower, bathroom, water
🛁 bathtub, bath
🚽 toilet, bathroom
🧻 toilet paper, tissue
🧼 soap, cleaning, hygiene
🧽 sponge, cleaning
🧹 broom, cleaning, maid, sweep
🧴 lotion, bottle, toiletries, shampoo
🪥 toothbrush, dental
🪒 razor, shaving, grooming
💡 light bulb, electricity, idea
🔌 plug, electricity, power
🔋 battery, charge
⚡ lightning, electricity, power, energy
🔥 fire, gas, hot
🛢️ oil drum, fuel
🚰 tap water, supply, utility
🧯 fire extinguisher, safety
🔧 wrench, repair, tools
🔨 hammer, tools, construction
🪛 screwdriver, tools, repair
🪚 saw, carpentry
🧰 toolbox, repair, maintenance
🪜 ladder
🧱 brick, construction
🎨 palette, art, paint
🖌️ paintbrush, art
🖼️ picture frame, art
🚗 car, auto, vehicle
🚙 suv, car
🚕 taxi, cab, ride
🛺 auto rickshaw, rickshaw, tuk tuk
🚌 bus, transport, public transport
🚇 metro, subway, train
🚆 train, railway, rail
🚄 bullet train, fast train
🚂 steam train, locomotive
🚲 bicycle, bike, cycle
🛴 kick scooter
🏍️ motorcycle, bike
⛽ fuel pump, petrol, diesel, gas station
🅿️ parking, car park
🚦 traffic light, signal
🛣️ highway, road, toll
🛞 tyre, wheel, tire
✈️ airplane, flight, travel
🛫 departure, takeoff, flight
🛬 arrival, landing, flight
🚀 rocket, launch, startup
🛳️ ship, cruise, ferry
⛵ sailboat, boat
🚢 ship
🧳 luggage, suitcase, trip, travel
🎒 backpack, school bag, trip
🗺️ map, world, trip, travel
🧭 compass, navigation
🏖️ beach, holiday, vacation
🏝️ island, holiday, vacation
⛰️ mountain, trek, hiking
🏕️ camping, tent, outdoors
🏨 hotel, stay, lodging
🛎️ bell, hotel, service
🎫 ticket, pass, entry
🎟️ admission ticket, event, show
🎬 clapper board, movies, film, cinema
🎥 movie camera, film
📺 television, tv, streaming, subscription
📻 radio
🎧 headphones, music, audio
🎵 music note, song
🎶 music notes, songs, streaming
🎤 microphone, karaoke, singing
🎸 guitar, music, band
🎹 piano, keyboard, music
🥁 drum, music
🎮 video game, gaming, console
🕹️ joystick, gaming, arcade
🎲 dice, games, board game
♟️ chess, strategy, game
🧩 puzzle, jigsaw, game
🎰 slot machine, casino, gambling
🎯 target, darts, goal
🎳 bowling
🏏 cricket, bat, sports
⚽ football, soccer, ball, sports
🏀 basketball, sports
🏸 badminton, shuttle, sports
🎾 tennis, sports
🏓 table tennis, ping pong
🏊 swimming, pool, sports
🏋️ weightlifting, gym, fitness
🧘 yoga, meditation, wellness
🚴 cycling, bike, fitness
🏃 running, jogging, fitness
🥊 boxing, gloves
⛳ golf
🪁 kite
🎣 fishing
🏥 hospital, medical, health
🩺 stethoscope, doctor, checkup
💊 pill, medicine, pharmacy, tablet
💉 syringe, injection, vaccine
🩹 bandage, first aid
🦷 tooth, dentist, dental
👓 glasses, spectacles, optician
🕶️ sunglasses, shades
🧬 dna, lab, genetics
🧪 test tube, lab test
🩸 blood, blood test
🌡️ thermometer, fever, temperature
😷 mask, sick, health
🧑‍⚕️ doctor, health worker, nurse
💆 massage, spa, wellness
💇 haircut, salon, barber
💅 nails, manicure, beauty
💄 lipstick, makeup, beauty
🪞 mirror, beauty
👗 dress, clothes, fashion
👕 t-shirt, shirt, clothes
👖 jeans, trousers, clothes
👔 necktie, formal, shirt
🧥 coat, jacket, clothes
🧣 scarf, winter
🧤 gloves, winter
🧦 socks
👟 sneaker, shoes, running shoes
👞 shoe, formal shoes
👠 high heel, shoes
👜 handbag, purse, bag
👛 purse, wallet
👝 pouch, clutch
🎩 hat, top hat
🧢 cap, baseball cap
💍 ring, jewellery, wedding
💎 gem, diamond, jewel
⌚ watch, wristwatch
👑 crown, king
🕰️ clock, mantelpiece
📱 mobile phone, smartphone, recharge
☎️ telephone, landline, call
📞 phone receiver, call
📶 signal bars, network, mobile data
📡 satellite dish, antenna, dth
💻 laptop, computer
🖥️ desktop computer, monitor
⌨️ keyboard, typing
🖱️ mouse, computer
🖨️ printer, printing, print, copy, xerox
📷 camera, photo
📸 camera flash, photo
📹 video camera
💾 floppy disk, save, storage
☁️ cloud, storage, internet
🌐 globe, internet, web, wifi
🛜 wireless, wifi, router
📧 email, mail, e-mail
✉️ envelope, letter, mail
📬 mailbox, post
📮 postbox, post, courier
📚 books, study, reading, library
📖 open book, reading
📓 notebook, notes
📝 memo, notes, writing
✏️ pencil, stationery, school
🖊️ pen, stationery
📏 ruler, stationery
📎 paperclip, office
📌 pushpin, pin
📅 calendar, date, schedule
🗓️ spiral calendar, plan
🗂️ card index dividers, files
📁 folder, files
📊 bar chart, report, statistics
📋 clipboard, list, checklist
🏫 school, education, fees
🎓 graduation cap, college, degree, education
🧮 abacus, calculator, maths
🔬 microscope, science
🔭 telescope, astronomy
⚖️ scales, law, legal, balance
🏛️ classical building, government, court, tax
📜 scroll, document, certificate
🪪 id card, identity, licence
🛂 passport control, immigration
🛃 customs
🛡️ shield, insurance, protection
☂️ umbrella, rain, insurance
🚨 siren, emergency, police
🚒 fire engine, firefighter
🚑 ambulance, emergency
👶 baby, infant, kid
🧒 child, kid, school
🧸 teddy bear, toy, kids
🍼 baby bottle, feeding
🪀 yo-yo, toy
👪 family, household
👫 couple, friends
🤝 handshake, deal, friends, help
👥 people, group, team
🙏 folded hands, thanks, prayer, donation
🕌 mosque, prayer, zakat
🛕 temple, hindu temple, donation, puja
⛪ church, prayer, donation
🕉️ om, puja, spiritual
🪔 diya, lamp, diwali, festival
🎆 fireworks, celebration, festival
🎉 party popper, celebration, party
🎊 confetti, celebration
🎈 balloon, party
🐶 dog, pet, puppy
🐱 cat, pet, kitten
🐹 hamster, pet
🐰 rabbit, pet
🐦 bird, pet
🐠 tropical fish, aquarium, pet
🐴 horse, riding
🐄 cow, dairy
🐾 paw prints, pet
🦴 bone, dog food, pet
🌱 seedling, plant, garden
🌿 herb, plant
🌳 tree, nature, park
🌸 blossom, flower
🌹 rose, flower
🌻 sunflower, flower
💐 bouquet, flowers
🪴 potted plant, indoor plant
🌾 rice plant, farm, crop
🚜 tractor, farm
☀️ sun, sunny, solar
🌙 moon, night
⭐ star, favourite
🌈 rainbow
🌧️ rain, monsoon
❄️ snowflake, winter, cold, ac
🌬️ wind, fan, air
🧊 ice, cold, fridge
♻️ recycle, green, scrap
🗑️ wastebasket, trash, garbage
🚮 litter, dustbin
❤️ red heart, love, favourite
🧡 orange heart
💛 yellow heart
💚 green heart
💙 blue heart
💜 purple heart
🖤 black heart
✅ check mark, done, paid
❌ cross mark, cancel
⚠️ warning, caution, alert
❓ question mark, unknown, misc
❗ exclamation, important
➕ plus, add
➖ minus, subtract
🔁 repeat, recurring, subscription, emi
🔄 refresh, sync, renew
⏰ alarm clock, reminder, time
⏳ hourglass, pending, waiting
🔔 bell, notification, reminder
🏷️ label, price tag, tag
📍 pin, location, place
🏁 chequered flag, finish, goal
🚩 red flag, flag
🇮🇳 india flag, indian
🌍 earth, world, global
🆕 new
🆓 free
💯 hundred, perfect
✨ sparkles, new, clean, shine
🌟 glowing star, special
👍 thumbs up, good, ok
👎 thumbs down, bad
👏 clapping, well done
💪 muscle, strong, gym
🙂 smile, happy
😀 grin, happy
😍 heart eyes, love
😎 cool, sunglasses
🤔 thinking, unsure
😴 sleeping, rest
🤒 sick, ill
🤷 shrug, unknown, miscellaneous
🧑‍💻 developer, computer work, freelance
🧑‍🍳 cook, chef, kitchen
🧑‍🏫 teacher, tuition, school
🧑‍🔧 mechanic, repair, service
🧑‍🌾 farmer, agriculture
👷 construction worker, builder, contractor
👮 police, fine, law
💼 briefcase, work, business, salary
🗃️ card file box, archive
📇 card index, contacts
🧲 magnet
🎼 sheet music, class
🛠️ hammer and wrench, tools, service
🏗️ building construction, renovation
🏭 factory, industry
🏰 castle, fort, heritage
🗼 tower, landmark
🎡 ferris wheel, fair, amusement park
🎢 roller coaster, theme park
🎠 carousel, fair, kids
🏟️ stadium, match, sports
🎭 theatre, drama, performing arts
`

export const EMOJI = RAW.trim()
  .split('\n')
  .map((line) => {
    const space = line.indexOf(' ')
    return { char: line.slice(0, space), words: line.slice(space + 1).toLowerCase() }
  })
  .filter((e, i, all) => e.char && all.findIndex((o) => o.char === e.char) === i)

// Emoji whose name or words contain every typed word.
export function searchEmoji(query) {
  const terms = query.toLowerCase().split(/\s+/).filter(Boolean)
  if (terms.length === 0) return EMOJI
  return EMOJI.filter((e) => terms.every((t) => e.words.includes(t)))
}

// One emoji, as the browser counts it: a single grapheme made of pictographs, a flag, or a keycap. The server checks
// again; this only saves a round trip.
export function isOneEmoji(value) {
  const text = value.trim()
  if (!text) return false
  const parts =
    typeof Intl !== 'undefined' && Intl.Segmenter
      ? [...new Intl.Segmenter(undefined, { granularity: 'grapheme' }).segment(text)]
      : [text]
  return (
    parts.length === 1 && /^(?:\p{Extended_Pictographic}|\p{Regional_Indicator}{2}|[0-9#*]️?⃣)/u.test(text)
  )
}

// An icon to show: the value when it is one emoji, else nothing (an account icon typed as words before Phase 22.13).
export function shownIcon(value) {
  return value && isOneEmoji(value) ? value : null
}
